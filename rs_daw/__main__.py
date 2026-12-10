"""Allow ``python3 -m rs_daw <command>`` as a shorthand for ``python3 -m rs_daw.cli <command>``."""

from rs_daw.cli import main

raise SystemExit(main())
