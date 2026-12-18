import sys
sys.path[:0] = [p for p in (__file__.rsplit("/", 2)[0],) if p not in sys.path]
from deploy.rollout_transaction import Config as Config  # noqa: E402
from deploy.rollout_driver import bind_facade  # noqa: E402
bind_facade(globals(), __name__)
