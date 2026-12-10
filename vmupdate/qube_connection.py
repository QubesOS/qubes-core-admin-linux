# coding=utf-8
#
# The Qubes OS Project, http://www.qubes-os.org
#
# Copyright (C) 2022  Piotr Bartman <prbartman@invisiblethingslab.com>
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301,
# USA.

import argparse
import os
import shutil
import signal
import subprocess
import tempfile
import concurrent.futures
from os.path import join
from subprocess import CalledProcessError
from logging import Logger
from typing import IO, Iterator, List, Optional, Self, Any, Tuple, Type

import qubesadmin
import qubesadmin.exc
from qubesadmin.vm import QubesVM
from vmupdate.agent.source.args import AgentArgs
from vmupdate.agent.source.log_config import LOGPATH, LOG_FILE
from vmupdate.agent.source.status import StatusInfo, FinalStatus, FormatedLine
from vmupdate.agent.source.common.process_result import ProcessResult
from vmupdate.utils import shutdown_domains


class QubeConnection:
    """
    Run scripts in the qube.

    1. Initialize the state of connection.
    2. Transfer files to a new directory, start the qube if not running.
    3. Run an entrypoint script, return the output.
    4. On close, remove the created directory,
       stop the qube if it was started by this connection.
    """

    PYTHON_PATH = "/usr/bin/python3"

    # Limits on what is kept from each output stream of a command run in the
    # qube, which can send any amount of output. The rest is read and dropped.
    MAX_LINE_BYTES = 64 * 1024
    MAX_OUTPUT_LINES = 100_000
    MAX_OUTPUT_BYTES = 10 * 1024 * 1024
    TRUNCATED_LINE = b"[qubes-vm-update: output truncated]\n"

    def __init__(
        self,
        qube: QubesVM,
        dest_dir: str | None,
        cleanup: bool,
        logger: Logger,
        show_progress: bool,
        status_notifier: Any,
    ) -> None:
        self.qube = qube
        self.dest_dir = dest_dir
        self.cleanup = cleanup
        self.logger = logger
        self.show_progress = show_progress
        self.status_notifier = status_notifier
        self.status = FinalStatus.ERROR
        self._initially_running = None
        self.__connected = False

    def __enter__(self) -> Self:
        self._initially_running = self.qube.is_running()
        self.__connected = True
        return self

    def __exit__(
        self,
        exc_type: Type[BaseException],
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        """
        Do cleanup.

        1. If a progress collector is provided, send a signal that the update
           has been completed.
        2. Delete the uploaded files from the updated qube.
        3. Shut down qube if it wasn't running before the update.
        """
        self.status_notifier.put(StatusInfo.done(self.qube, self.status))

        if self.cleanup:
            self.logger.info("Remove %s", self.dest_dir)
            try:
                assert self.dest_dir is not None
                self._run_shell_command_in_qube(
                    self.qube, ["rm", "-r", self.dest_dir]
                )
            except Exception as err:
                self.logger.error(
                    "Cannot remove %s, because of error: %s",
                    self.dest_dir,
                    str(err),
                )

        if self.qube.is_running() and not self._initially_running:
            if self._has_assigned_pci_devices(self.qube):
                self.logger.info(
                    "Waiting for full shutdown %s (PCI devices assigned)",
                    self.qube.name,
                )
                shutdown_domains([self.qube], self.logger)
            else:
                self.logger.info("Shutdown %s", self.qube.name)
                self.qube.shutdown()

        self.__connected = False

    @staticmethod
    def _has_assigned_pci_devices(vm: QubesVM) -> bool:
        """Return True when VM has assigned PCI devices."""
        try:
            return any(vm.devices["pci"].get_assigned_devices())
        except qubesadmin.exc.QubesDaemonAccessError:
            return False

    def transfer_agent(self, src_dir: str) -> ProcessResult:
        """
        Copy a directory content to the workdir in the qube.

        :param src_dir: str: path to local (dom0) directory
        """
        assert self.__connected  # open the connection first
        assert self.dest_dir is not None

        arch_format = ".tar.gz"

        arch_dir = tempfile.mkdtemp()
        root_dir = os.path.dirname(src_dir)
        base_dir = os.path.basename(src_dir.strip(os.sep))
        src_arch = join(arch_dir, base_dir + arch_format)
        dest_arch = join(self.dest_dir, base_dir + arch_format)
        shutil.make_archive(
            base_name=join(arch_dir, base_dir),
            format="gztar",
            root_dir=root_dir,
            base_dir=base_dir,
        )

        command = ["mkdir", "-p", self.dest_dir]
        result = self._run_shell_command_in_qube(self.qube, command)
        if result:
            return result

        result += self._copy_file_from_dom0(src_arch, dest_arch)
        if result:
            return result

        command = ["tar", "-xzf", dest_arch, "-C", self.dest_dir]
        result += self._run_shell_command_in_qube(self.qube, command)
        return result

    def _copy_file_from_dom0(self, src: str, dest: str) -> ProcessResult:
        write_dest = ["cat", ">", dest]
        command = " ".join(write_dest)
        self.logger.debug("run command: %s < %s", command, src)
        try:
            with open(src, "rb") as file:
                shell_input = self.qube.prepare_input_for_vmshell(
                    command, file.read()
                )
                proc = self.qube.run_service("qubes.VMShell", user="root")
                untrusted_stdout_and_stderr = self._communicate_limited(
                    proc, shell_input
                )
                if proc.returncode:
                    raise CalledProcessError(
                        proc.returncode, command, *untrusted_stdout_and_stderr
                    )
                result = ProcessResult.from_untrusted_out_err(
                    *untrusted_stdout_and_stderr
                )
            if result.code:
                raise OSError(f"Command returns code: {result.code}")
        except OSError as exc:
            result = ProcessResult(1, str(exc))

        return result

    def run_entrypoint(
        self, entrypoint_path: str | List, agent_args: argparse.Namespace
    ) -> ProcessResult:
        """
        Run a script in the qube.

        :param entrypoint_path: path to the entrypoint.py in the qube
        :param agent_args: args for agent entrypoint
        :return: return code and output of the script
        """
        if isinstance(entrypoint_path, str):
            command = [
                QubeConnection.PYTHON_PATH,
                entrypoint_path,
                *AgentArgs.to_cli_args(agent_args),
            ]
        else:
            command = entrypoint_path

        result = self._run_shell_command_in_qube(
            self.qube, command, show=self.show_progress
        )

        return result

    def read_logs(self) -> ProcessResult:
        """
        Read vm logs file.
        """
        # tail: a well-behaving qube sends the end of a long log, where errors
        # are; the size limit is still applied when reading the output
        command = [
            "tail",
            "-c",
            str(QubeConnection.MAX_OUTPUT_BYTES),
            str(join(LOGPATH, LOG_FILE)),
        ]
        result = self._run_shell_command_in_qube(self.qube, command)
        return result

    def _run_shell_command_in_qube(
        self, target: QubesVM, command: List[str], show: bool = False
    ) -> ProcessResult:
        self.logger.debug(
            "run command in %s: %s", target.name, " ".join(command)
        )
        if not show:
            return self._run_command_and_wait_for_output(target, command)
        return self._run_command_and_actively_report_progress(target, command)

    def _run_command_and_wait_for_output(
        self, target: QubesVM, command: List[str]
    ) -> ProcessResult:
        self.logger.debug("Wait for output")
        result = ProcessResult()
        try:
            if self.qube.klass == "AdminVM":
                proc = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
            else:
                proc = target.run_service(
                    "qubes.VMExec+"
                    + qubesadmin.utils.encode_for_vmexec(command),
                    user="root",
                )
            untrusted_stdout_and_stderr = self._communicate_limited(proc)
            if proc.returncode:
                raise CalledProcessError(
                    proc.returncode,
                    command,
                    output=untrusted_stdout_and_stderr[0]
                    + untrusted_stdout_and_stderr[1],
                )
            result += ProcessResult.from_untrusted_out_err(
                *untrusted_stdout_and_stderr
            )
        except CalledProcessError as err:
            if err.returncode == 100:
                self.status = FinalStatus.NO_UPDATES
                ret_code = 0
            else:
                self.logger.error(str(err))
                ret_code = err.returncode
            result = ProcessResult.from_untrusted_out_err(
                err.output, err.output
            )
            result.code = ret_code
        except Exception as err:
            result = ProcessResult(1, "", str(err))
        return result

    def _run_command_and_actively_report_progress(
        self, target: QubesVM, command: List[str]
    ) -> ProcessResult:
        self.logger.debug("Progress reporting enabled.")
        if self.qube.klass == "AdminVM":
            proc = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        elif "--download-only" in command:
            # for download-only commands, run with fakeroot
            proc = target.run_service(
                "qubes.VMExec+"
                + qubesadmin.utils.encode_for_vmexec(["fakeroot"] + command),
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
            )
        else:
            proc = target.run_service(
                "qubes.VMExec+" + qubesadmin.utils.encode_for_vmexec(command),
                user="root",
                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
            )

        self.logger.debug("Fetching agent process stdout/stderr.")
        with concurrent.futures.ThreadPoolExecutor() as executor:
            # Submit the methods to the executor
            future_err = executor.submit(self._collect_stderr, proc=proc)
            future_out = executor.submit(self._collect_stdout, proc=proc)

            result = ProcessResult.from_untrusted_out_err(
                future_out.result(), future_err.result()
            )

        result.code = proc.wait()
        self.logger.debug("Agent process finished.")
        if result.code == 100:
            self.status = FinalStatus.NO_UPDATES
            result.code = 0
        return result

    def _collect_stderr(self, proc: subprocess.Popen) -> bytes:
        progress_finished = False
        if proc.stderr is None:
            return b""
        for untrusted_line in self._limited_lines(proc.stderr):
            line = ProcessResult.sanitize_output(untrusted_line, single=True)
            if not line:
                continue
            if not progress_finished:
                progress = self._parse_progress(line)
                if progress is None:
                    self.status_notifier.put(
                        FormatedLine(self.qube.name, "err", line)
                    )
                    continue

                if progress == 100.0:
                    progress_finished = True
                self.status_notifier.put(
                    StatusInfo.updating(self.qube, progress)
                )
            else:
                self.status_notifier.put(
                    FormatedLine(self.qube.name, "err", line)
                )

        proc.stderr.close()
        self.logger.debug("Agent stderr closed.")

        return b""

    @staticmethod
    def _parse_progress(line: str) -> Optional[float]:
        """
        Return the percentage at the end of a line from the qube, or None if
        the line does not end with a number from 0 to 100.
        """
        words = line.split()
        if not words:
            return None
        try:
            progress = float(words[-1])
        except ValueError:
            return None
        if not 0.0 <= progress <= 100.0:
            return None
        return progress

    def _collect_stdout(self, proc: subprocess.Popen) -> bytes:
        if proc.stdout is None:
            return b""
        for untrusted_line in self._limited_lines(proc.stdout):
            line = ProcessResult.sanitize_output(untrusted_line, single=True)
            if line:
                self.status_notifier.put(
                    FormatedLine(self.qube.name, "out", line)
                )

        proc.stdout.close()
        self.logger.debug("Agent stdout closed.")

        return b""

    @classmethod
    def _limited_lines(cls, untrusted_stream: IO[bytes]) -> Iterator[bytes]:
        """
        Yield the lines of the stream, cut to MAX_LINE_BYTES. After
        MAX_OUTPUT_LINES lines or MAX_OUTPUT_BYTES bytes, yield TRUNCATED_LINE
        and drop the rest of the stream.
        """
        lines = size = 0
        while True:
            untrusted_line = untrusted_stream.readline(cls.MAX_LINE_BYTES)
            if not untrusted_line:
                return
            rest = untrusted_line
            while not rest.endswith(b"\n"):
                # drop the rest of an overlong line
                rest = untrusted_stream.readline(cls.MAX_LINE_BYTES)
                if not rest:
                    break
            lines += 1
            size += len(untrusted_line)
            if lines > cls.MAX_OUTPUT_LINES or size > cls.MAX_OUTPUT_BYTES:
                yield cls.TRUNCATED_LINE
                cls._drop(untrusted_stream)
                return
            yield untrusted_line

    @classmethod
    def _read_limited(cls, untrusted_stream: IO[bytes]) -> bytes:
        """
        Read the stream to its end, keeping its first MAX_OUTPUT_BYTES bytes.
        """
        untrusted_data = untrusted_stream.read(cls.MAX_OUTPUT_BYTES)
        if untrusted_stream.read(1):
            cls._drop(untrusted_stream)
            untrusted_data += b"\n" + cls.TRUNCATED_LINE
        return untrusted_data

    @classmethod
    def _drop(cls, untrusted_stream: IO[bytes]) -> None:
        """
        Read the rest of the stream and discard it, so that the command in the
        qube can finish.
        """
        while untrusted_stream.read(cls.MAX_LINE_BYTES):
            pass

    def _communicate_limited(
        self, proc: subprocess.Popen, stdin_data: Optional[bytes] = None
    ) -> Tuple[bytes, bytes]:
        """
        Like `proc.communicate(stdin_data)`, but keep at most MAX_OUTPUT_BYTES
        of each of stdout and stderr.
        """
        assert proc.stdout is not None and proc.stderr is not None
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future_out = executor.submit(self._read_limited, proc.stdout)
            future_err = executor.submit(self._read_limited, proc.stderr)
            if proc.stdin is not None:
                try:
                    if stdin_data:
                        proc.stdin.write(stdin_data)
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            untrusted_stdout_and_stderr = (
                future_out.result(),
                future_err.result(),
            )
        proc.stdout.close()
        proc.stderr.close()
        proc.wait()
        return untrusted_stdout_and_stderr
