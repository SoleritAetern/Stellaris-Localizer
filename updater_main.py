"""Entry point for the independent PyInstaller onefile Updater.exe.

No dependency on the main onedir _internal. Startup confirmation precedes user work.
"""

import argparse
from dataclasses import asdict
import json
import sys

from src.update_handoff import HandoffResult, error_code
from src.update_installation import InstallationReason, startup_refusal
from src.update_process import Channel, ProtocolError
from src.updater import run_updater
from src.update_recovery import run_guard
from src.update_apply import recover_installation


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ProtocolError("invalid_arguments")


def main(argv=None):
    try:
        if sys.platform != "win32":
            raise ProtocolError("unsupported_platform")
        parser = _Parser(add_help=False, allow_abbrev=False)
        parser.add_argument("--recover")
        parser.add_argument("--standby", action="store_true")
        parser.add_argument("--request")
        parser.add_argument("--read-handle", type=int)
        parser.add_argument("--write-handle", type=int)
        args = parser.parse_args(argv)
        if args.recover is not None:
            if args.standby or any(value is not None for value in (args.request, args.read_handle, args.write_handle)):
                raise ProtocolError("invalid_arguments")
            result = recover_installation(args.recover)
        else:
            if args.request is None or args.read_handle is None or args.write_handle is None:
                raise ProtocolError("invalid_arguments")
            if not all(0 < value < 2**64 for value in (args.read_handle, args.write_handle)):
                raise ProtocolError("invalid_pipe")
            channel = Channel(args.read_handle, args.write_handle)
            result = run_guard(args.request, channel) if args.standby else run_updater(args.request, channel)
    except Exception as error:
        result = HandoffResult(False, error_code(error))
    payload = asdict(result)
    notice = payload.pop("notice", "")
    if notice:
        startup_refusal(InstallationReason(notice))
    if sys.stdout is not None:
        try:
            print(json.dumps(payload), flush=True)
        except OSError:
            pass
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
