# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Persistent standard-library client. Can be used outside Blender without importing bpy."""

import json
import os
import socket
import stat
import struct
import time
from pathlib import Path

MAX_FRAME = 8 * 1024 * 1024


class BridgeError(RuntimeError):
    def __init__(self, error):
        self.error = error
        message = error.get("message", str(error))
        data = error.get("data", {})
        if data.get("kind") == "IDEMPOTENCY_CONFLICT" and "job_id" in data:
            changed = ", ".join(data["differing_fields"])
            if data.get("fields_truncated"):
                changed += ", …"
            message += f" (original job {data['job_id']} is {data['state']}, changed fields: {changed})"
        super().__init__(message)


class Client:
    @classmethod
    def for_pid(cls, pid, *, client_id="local-cli", timeout=30):
        """Reconnect to a particular running Blender, including after its bridge restarts."""
        if type(pid) is not int or pid <= 0:
            raise ValueError("A positive Blender process ID is required")
        uid = os.getuid()
        for directory in Path("/tmp").glob("blender-agent-*"):
            path = directory / "session.json"
            try:
                parent = directory.lstat()
                if parent.st_uid != uid or not stat.S_ISDIR(parent.st_mode) or parent.st_mode & 0o077:
                    continue
                info = path.lstat()
                if info.st_uid != uid or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                    continue
                record = json.loads(path.read_text())
                if (not isinstance(record, dict) or record.get("pid") != pid or
                        record.get("endpoint") != str(directory / "bridge.sock")):
                    continue
                return cls(path, client_id=client_id, timeout=timeout, _peer_pid=pid)
            except (FileNotFoundError, ConnectionRefusedError, ProcessLookupError, json.JSONDecodeError):
                continue  # A stopped service or a descriptor still being written.
        raise ConnectionError(f"No running Blender agent bridge for PID {pid}")

    def __init__(self, descriptor, *, client_id="local-cli", timeout=30, _peer_pid=None):
        self.descriptor = json.loads(Path(descriptor).read_text())
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.socket.settimeout(timeout)
            self.socket.connect(self.descriptor["endpoint"])
            if _peer_pid is not None:
                peer, uid, _ = struct.unpack("3i", self.socket.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
                if (peer, uid) != (_peer_pid, os.getuid()):
                    raise ProcessLookupError("Session endpoint does not belong to the selected Blender")
            self.sequence = 0
            self.sent_bytes = 0
            self.received_bytes = 0
            self._recipe_descriptions = {}
            self.hello = self.call("bridge.hello", {
                "token": self.descriptor["token"], "client_id": client_id, "protocol_major": 1,
            })
        except BaseException:
            self.socket.close()
            raise

    def _read_exact(self, length):
        result = bytearray()
        while len(result) < length:
            chunk = self.socket.recv(length - len(result))
            if not chunk:
                raise ConnectionError("Bridge connection closed")
            result.extend(chunk)
        return result

    def call(self, method, params=None):
        self.sequence += 1
        request = {"jsonrpc": "2.0", "id": self.sequence, "method": method, "params": params or {}}
        payload = json.dumps(request, separators=(",", ":"), allow_nan=False).encode()
        if len(payload) > MAX_FRAME:
            raise ValueError("Request exceeds frame limit")
        self.socket.sendall(struct.pack("!I", len(payload)) + payload)
        self.sent_bytes += len(payload) + 4
        length, = struct.unpack("!I", self._read_exact(4))
        if length > MAX_FRAME:
            raise ValueError("Response exceeds frame limit")
        result = json.loads(self._read_exact(length))
        self.received_bytes += length + 4
        if result.get("id") != self.sequence:
            raise RuntimeError("Mismatched response id")
        if "error" in result:
            raise BridgeError(result["error"])
        return result["result"]

    def recover_job(self, operation_key, *, session_id):
        """Read the original outcome after a lost reply, using the same client identity."""
        return self.call("job.lookup", {"operation_key": operation_key, "session_id": session_id})

    def wait(self, job_id, *, timeout=120, interval=0.02):
        deadline = time.monotonic() + timeout
        def active(status):
            return status['state'] in {'queued', 'running', 'preparing', 'validating', 'capturing', 'applying', 'discarding'} or (
                status['state'] == 'ready' and status.get('auto_apply', False))
        while time.monotonic() < deadline:
            if 'job.wait' in self.hello.get('capabilities', []):
                socket_timeout = self.socket.gettimeout()
                interval_limit = min(25, socket_timeout * .8) if socket_timeout is not None else 25
                duration = max(1, int(min(interval_limit, deadline - time.monotonic()) * 1000))
                result = self.call('job.wait', {'job_id': job_id, 'timeout_ms': duration})
                if not active(result):
                    return result
                continue
            result = self.call("job.status", {"job_id": job_id, "include_result": False})
            if not active(result):
                complete = self.call("job.status", {"job_id": job_id})
                if not active(complete):
                    return complete
            time.sleep(interval)
        raise TimeoutError(f"Job {job_id} is still running; query it rather than resubmitting")

    def describe_recipe(self, recipe_id):
        """Revalidate a cached schema by digest without retransmitting its full definition."""
        previous = self._recipe_descriptions.get(recipe_id)
        parameters = {'id': recipe_id}
        if previous:
            parameters['if_schema_sha256'] = previous['schema_sha256']
        result = self.call('recipes.describe', parameters)
        if result.get('not_modified'):
            return json.loads(json.dumps(previous))
        self._recipe_descriptions[recipe_id] = result
        return json.loads(json.dumps(result))

    def close(self):
        self.socket.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def main():
    import argparse
    import sys
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument('--session', type=Path, help='Private session.json descriptor')
    target.add_argument('--pid', type=int, help='Reconnect to this running Blender process')
    parser.add_argument('--params', type=Path, help='JSON parameter file, or - for stdin')
    parser.add_argument('--client-id', default='local-cli')
    parser.add_argument('--wait', action='store_true', help='Wait for a submitted job')
    parser.add_argument('method')
    args = parser.parse_args()
    params = json.loads(sys.stdin.read() if str(args.params) == '-' else args.params.read_text()) if args.params else {}
    connect = Client.for_pid if args.pid is not None else Client
    with connect(args.pid if args.pid is not None else args.session, client_id=args.client_id) as client:
        result = client.call(args.method, params)
        if args.wait:
            result = client.wait(result['job_id'])
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
