"""Interface for communicating with the snapd REST API over sockets.

Reference: https://snapcraft.io/docs/snapd-api
"""

import json
import logging
import re
from contextlib import suppress
from io import StringIO
from time import sleep
from urllib.parse import urlencode

import yaml
from invoke.exceptions import Failure, ThreadException
from paramiko.ssh_exception import SSHException

from toolbox.interfaces import DeviceInterface

logger = logging.getLogger(__name__)

# Bound both each socket request and the total number of attempts. Slow devices
# can take a while to settle after snap changes or interface connections.
SNAPD_REQUEST_TIMEOUT = 30
SNAPD_RETRY_DELAYS = (2, 4, 8, 16, 30)


class SnapdAPIError(Exception):
    pass


class SnapdAPIClient(DeviceInterface):
    """Client for the snapd REST API.

    At the moment, only GET requests to the API are supported. Essentially,
    this is for retrieving detailed snap information in an easy-to-process
    format, instead of using `snap` commands and parsing their output.

    Here's an example of the equivalent manual way of submitting a GET request
    to a snapd API endpoint and retrieving the response:
    ```
    printf 'GET /v2/connections?select=all HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n' | \
    nc -U /run/snapd.socket
    ```
    Note that `curl` could also be used but is not installed by default on
    all devices.
    """

    @staticmethod
    def create_get_request_url(endpoint: str, params: dict | None = None) -> str:
        """Build the GET request URL for a snapd API endpoint."""
        query = "?" + urlencode(params, doseq=True) if params else ""
        return f"GET /v2/{endpoint}{query}"

    @staticmethod
    def create_get_request(url: str) -> str:
        """Build the HTTP request string for the given URL."""
        return f"{url} HTTP/1.1\r\nHost: snapd.socket\r\nConnection: close\r\n\r\n"

    @staticmethod
    def parse_header(raw_header: str) -> dict:
        """Parse HTTP response header into a dictionary."""
        header_lines = [line.strip() for line in re.split(r"\n|\r\n", raw_header)]
        status = header_lines[0].split(maxsplit=2)
        header = {"status": {"status-code": status[1]}}
        with suppress(IndexError):
            header["status"]["reason"] = status[2]
        for header_line in header_lines[1:]:
            with suppress(ValueError):
                field, value = header_line.split(": ")
                header[field] = value
        return header

    @staticmethod
    def parse_chunked_body(raw_body: str) -> str:
        """Parse HTTP response body that has been chunked transfer-encoded.

        https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Transfer-Encoding#chunked
        """
        body_parts = []
        chunk_size_hex, raw_body = re.split(r"\n|\r\n", raw_body, maxsplit=1)
        chunk_size = int(chunk_size_hex.strip(), base=16)
        while chunk_size > 0:
            body_parts.append(raw_body[:chunk_size])
            raw_body = raw_body[chunk_size:].lstrip()
            chunk_size_hex, raw_body = re.split(r"\n|\r\n", raw_body, maxsplit=1)
            chunk_size = int(chunk_size_hex.strip(), base=16)
        return "".join(body_parts)

    @classmethod
    def parse(cls, response: str) -> tuple[dict, str]:
        """Parse HTTP response into header dict and body string."""
        raw_header, raw_body = re.split(r"\n\n|\r\n\r\n", response, maxsplit=1)
        header = cls.parse_header(raw_header)
        if header.get("Transfer-Encoding") == "chunked":
            body = cls.parse_chunked_body(raw_body)
        else:
            body = raw_body
        return header, body

    @staticmethod
    def parse_json(response: str) -> dict[str, str]:
        """Extract and parse JSON content from response body."""
        json_match = re.search(r"{.*}", response, re.DOTALL)
        if json_match is None:
            raise SnapdAPIError(
                f"Unable to extract application/json content from response: {response}"
            )
        json_contents_str = json_match.group(0)
        try:
            json_contents = json.loads(json_contents_str)
        except json.decoder.JSONDecodeError as error:
            raise SnapdAPIError(
                f"Unable to parse application/json content: {json_contents_str}"
            ) from error
        return json_contents

    @staticmethod
    def parse_assertions(body: str) -> dict:
        """Parse assertion content from response body."""
        parts = re.split(r"\n\n|\r\n\r\n", body)
        try:
            return [yaml.safe_load(part) for part in parts[:-1]]
        except yaml.YAMLError as error:
            raise SnapdAPIError(
                f"Unable to parse application/x.ubuntu.assertion content: {body}"
            ) from error

    def get(
        self,
        endpoint: str,
        params: dict | None = None,
        timeout: int | None = None,
        *,
        retry_delays: tuple[int, ...] = SNAPD_RETRY_DELAYS,
    ) -> dict:
        """Make a GET request to snapd, retrying transient transport failures.

        ``timeout`` is the per-attempt timeout, not a deadline for all retries.
        Pass an empty ``retry_delays`` when the caller already retries. HTTP and
        parsing errors are reported immediately rather than retried.
        """
        url = self.create_get_request_url(endpoint, params)
        request = self.create_get_request(url)
        for attempt in range(len(retry_delays) + 1):
            try:
                response = self.device.run(
                    ["nc", "-q", "1", "-U", "/run/snapd.socket"],
                    # The previous attempt may have consumed its input stream.
                    in_stream=StringIO(request),
                    echo_stdin=False,
                    hide=True,
                    timeout=timeout if timeout is not None else SNAPD_REQUEST_TIMEOUT,
                )
                if response.ok and response.stdout:
                    break
                error = response.stderr or (
                    f"Command failed with exit code {response.exited}"
                    if response.stdout
                    else "No response"
                )
            except (Failure, ThreadException, SSHException, OSError, EOFError) as exc:
                error = str(exc) or type(exc).__name__

            if attempt == len(retry_delays):
                raise SnapdAPIError(error)
            delay = retry_delays[attempt]
            logger.warning(
                "Snapd request %s failed: %s; retrying in %s seconds",
                url,
                error,
                delay,
            )
            sleep(delay)

        try:
            header, body = self.parse(response.stdout)
        except ValueError as e:
            # If an invalid chunk is returned, the function will throw
            raise SnapdAPIError(
                f"Invalid reponse header or body. Failed to parse: {response.stdout}"
                f"\nParsing failed with error: {e}"
            )
        status = header["status"]
        if status["status-code"] != "200":
            try:
                reason_message = f" ({status['reason']})"
            except KeyError:
                reason_message = ""
            raise SnapdAPIError(
                f"Response {status['status-code']}{reason_message} to request {url}"
            )
        content_type = header.get("Content-Type")
        if content_type == "application/json":
            return self.parse_json(body)["result"]
        if content_type == "application/x.ubuntu.assertion":
            return self.parse_assertions(body)
        raise SnapdAPIError(f"Unable to parse content type: {content_type}")
