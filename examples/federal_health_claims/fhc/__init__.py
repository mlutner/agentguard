"""Federal Health Claims research pipeline — an AgentGuard dogfooding example.

Guarded multi-agent collection of public health/claims signals for the ~100
federal organizations served by Health Canada's Employee Assistance Services.
"""

import sys
from pathlib import Path

# The example lives inside the agentguard repo; make the SDK importable when
# running from this directory without an editable install.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

__version__ = "0.1.0"
