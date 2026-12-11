"""dir-sync: a one-way directory synchroniser (rsync-lite), stdlib only."""

from .executor import SyncReport, atomic_copy, execute_plan, sync
from .planner import Action, Plan, SyncSafetyError, build_plan, check_safety
from .scan import FileEntry, ScanResult, hash_file, is_included, scan_tree
from .verify import VerifyReport, verify

__version__ = "1.0.0"

__all__ = [
    "Action",
    "FileEntry",
    "Plan",
    "ScanResult",
    "SyncReport",
    "SyncSafetyError",
    "VerifyReport",
    "atomic_copy",
    "build_plan",
    "check_safety",
    "execute_plan",
    "hash_file",
    "is_included",
    "scan_tree",
    "sync",
    "verify",
]
