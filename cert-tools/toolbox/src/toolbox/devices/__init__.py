"""Device abstractions for executing commands locally and remotely."""

import io
import logging
import os
import posixpath
import shlex
from abc import ABC, abstractmethod
from collections.abc import Iterable

from fabric import Connection
from invoke import Context, Result
from invoke.exceptions import Failure, ThreadException
from paramiko.config import SSHConfig
from paramiko.ssh_exception import SSHException

from toolbox.devices.registry import DeviceInterfaceRegistry
from toolbox.interfaces import DeviceInterface

logger = logging.getLogger(__name__)


CommandType = str | Iterable[str]


class Device(ABC):
    """Abstract base class for devices that can execute commands."""

    def __init__(self, host: str, interfaces: Iterable[DeviceInterface] | None = None):
        self.host = host
        # the registry stores the interfaces to be attached to the device and validates their dependencies
        self.interfaces = DeviceInterfaceRegistry(interfaces or ())
        for interface in self.interfaces:
            interface.attach_to(self)

    def __str__(self):
        return f"{type(self).__name__}('{self.host}')"

    @staticmethod
    def _process(command: CommandType) -> str:
        """Convert command to string (fabric doesn't support lists)."""
        if isinstance(command, str):
            return command
        return shlex.join(command)

    @abstractmethod
    def run(self, command: CommandType, **kwargs) -> Result:  # pragma: no cover
        """Execute a command on the device."""
        raise NotImplementedError

    def write_remote_file(self, path: str, contents: str, hide: bool = True) -> Result:
        """Write contents to a root-owned file on the device."""
        return self.run(
            ["sudo", "tee", path],
            in_stream=io.StringIO(contents),
            hide=hide,
        )


class LocalHost(Device):
    """Device representing the local machine."""

    def __init__(self, interfaces: Iterable[DeviceInterface] | None = None):
        super().__init__(host="localhost", interfaces=interfaces)

    def run(self, command: CommandType, **kwargs) -> Result:
        """Execute a command locally."""
        command = self._process(command)
        try:
            return Context().run(command, warn=True, **kwargs)
        except (Failure, ThreadException, OSError) as error:
            return Result(exited=255, stderr=str(error))


class RemoteHost(Device):
    """Device representing a remote machine accessible via SSH."""

    def __init__(
        self,
        host: str,
        user: str | None = None,
        password: str | None = None,
        config: SSHConfig | None = None,
        interfaces: Iterable[DeviceInterface] | None = None,
    ):
        super().__init__(host=host, interfaces=interfaces)
        self.user = user
        self.password = password
        self.config = config

    def create_connection(self) -> Connection:
        """Create an SSH connection to the remote host."""
        # Password is passed via connect_kwargs, see:
        # https://docs.fabfile.org/en/latest/api/connection.html#connect-kwargs-arg
        # https://docs.paramiko.org/en/latest/api/client.html
        # Bound session-channel creation when reconnecting during a DUT reboot.
        connect_kwargs: dict[str, int | str] = {"channel_timeout": 10}
        if self.password:
            connect_kwargs["password"] = self.password
        return Connection(
            self.host, user=self.user, config=self.config, connect_kwargs=connect_kwargs
        )

    def run(self, command: CommandType, **kwargs) -> Result:
        """Execute a command remotely over SSH."""
        command = self._process(command)
        logger.debug(command)
        with self.create_connection() as connection:
            try:
                return connection.run(command, warn=True, **kwargs)
            except (SSHException, Failure, ThreadException, OSError) as error:
                return Result(command=command, exited=255, stderr=repr(error))

    def put(self, local_paths: Iterable[str], remote_dir: str, **kwargs) -> Result:
        """Copy files to a directory on the remote host over an SSH connection.

        :param local_paths: Paths to the local files to copy.
        :param remote_dir: Remote directory to copy the files into, created if missing.
        :return: Result object containing the outcome of the file transfer operation.
        """
        local_paths = list(local_paths)
        command = f"put {' '.join(local_paths)} to {remote_dir}"
        logger.debug(command)
        with self.create_connection() as connection:
            try:
                mkdir = connection.run(
                    self._process(["mkdir", "-p", remote_dir]), warn=True, hide=True
                )
                if mkdir.failed:
                    return mkdir
                remotes = [
                    connection.put(
                        local_path,
                        posixpath.join(remote_dir, os.path.basename(local_path)),
                        **kwargs,
                    ).remote
                    for local_path in local_paths
                ]
                return Result(command=command, stdout="\n".join(remotes), exited=0)
            except (SSHException, Failure, ThreadException, OSError) as error:
                return Result(command=command, exited=255, stderr=str(error))
