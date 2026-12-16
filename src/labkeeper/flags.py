"""Command-line flags that behave like Go's flag package.

labkeeper's commands take flags such as ``-config FILE``, ``--config=FILE`` and
``-json``. Like Go, parsing stops at the first argument that isn't a flag, an
unknown flag prints the usage and exits with status 2, and ``-h`` prints it and
exits with status 0.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

_TRUE = {"1", "t", "T", "TRUE", "true", "True"}
_FALSE = {"0", "f", "F", "FALSE", "false", "False"}


@dataclass
class _Flag:
    name: str
    usage: str
    default: str | bool
    is_bool: bool
    value: str | bool = ""


@dataclass
class FlagSet:
    name: str
    flags: dict[str, _Flag] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)

    def string(self, name: str, default: str, usage: str) -> None:
        self.flags[name] = _Flag(name, usage, default, False, default)

    def boolean(self, name: str, default: bool, usage: str) -> None:
        self.flags[name] = _Flag(name, usage, default, True, default)

    def get_str(self, name: str) -> str:
        v = self.flags[name].value
        assert isinstance(v, str)
        return v

    def get_bool(self, name: str) -> bool:
        return bool(self.flags[name].value)

    def usage(self) -> str:
        lines = [f"Usage of {self.name}:"]
        for name in sorted(self.flags):
            f = self.flags[name]
            head = f"  -{name}"
            if not f.is_bool:
                head += " string"
            default = ""
            if not f.is_bool and f.default != "":
                default = f' (default "{f.default}")'
            elif f.is_bool and f.default:
                default = " (default true)"
            lines.append(head)
            lines.append(f"    \t{f.usage}{default}")
        return "\n".join(lines) + "\n"

    def _fail(self, msg: str) -> None:
        sys.stderr.write(msg + "\n" + self.usage())
        raise SystemExit(2)

    def parse(self, argv: list[str]) -> list[str]:
        """Parse flags from argv and return the arguments after them."""
        args = list(argv)
        while args:
            s = args[0]
            if len(s) < 2 or s[0] != "-":
                break
            dashes = 1
            if s[1] == "-":
                dashes = 2
                if len(s) == 2:  # "--" ends the flags
                    args.pop(0)
                    break
            name = s[dashes:]
            if not name or name[0] in "-=":
                self._fail(f"bad flag syntax: {s}")
            args.pop(0)
            has_value, value = False, ""
            if "=" in name:
                name, value = name.split("=", 1)
                has_value = True
            f = self.flags.get(name)
            if f is None:
                if name in ("help", "h"):
                    sys.stderr.write(self.usage())
                    raise SystemExit(0)
                self._fail(f"flag provided but not defined: -{name}")
                return []
            if f.is_bool:
                if has_value:
                    if value in _TRUE:
                        f.value = True
                    elif value in _FALSE:
                        f.value = False
                    else:
                        self._fail(f'invalid boolean value "{value}" for -{name}: parse error')
                else:
                    f.value = True
            else:
                if not has_value:
                    if not args:
                        self._fail(f"flag needs an argument: -{name}")
                    value = args.pop(0)
                f.value = value
        self.args = args
        return args
