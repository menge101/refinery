import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:  # pragma: no cover
    sys.path.insert(0, str(ROOT))


from invoke import Collection
from . import bitbucket, refine

ns = Collection()
ns.add_collection(bitbucket.bitbucket_tasks)
ns.add_collection(refine.refine_tasks)
