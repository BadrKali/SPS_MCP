import sys

if len(sys.argv) > 1 and sys.argv[1] == "login":
    from . import auth
    t = auth.login()
    print("logged in:", auth.status())
elif len(sys.argv) > 1 and sys.argv[1] == "status":
    from . import auth
    print(auth.status())
else:
    from .server import main
    main()
