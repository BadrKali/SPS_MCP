import sys

args = sys.argv[1:]
cmd = args[0] if args else ""


def _opt(name: str) -> str:
    return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else ""


if cmd == "login":
    # login [--add] [--account NAME]   (--switch is the old spelling of --add)
    from . import auth
    auth.login(add_account="--add" in args or "--switch" in args, account=_opt("--account"))
    print("logged in:", auth.status())
elif cmd == "logout":
    # logout [NAME]
    from . import auth
    print("logged out:", auth.logout(args[1] if len(args) > 1 else ""))
elif cmd in ("status", "accounts"):
    from . import auth
    print(auth.status() if cmd == "status" else auth.list_accounts())
else:
    from .server import main
    main()
