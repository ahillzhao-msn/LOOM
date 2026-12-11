"""Windows: keep child processes from opening a console window."""
import subprocess

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
