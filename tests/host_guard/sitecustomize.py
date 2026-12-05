"""Carry the test guard into ordinary Python subprocess fixtures."""
import os

if os.environ.get("_AGENTOPS_TEST_ROOT"):
    try:
        from guard import activate, redirect_system_defaults

        root = os.environ["_AGENTOPS_TEST_ROOT"]
        activate(root, os.environ["_AGENTOPS_TEST_OLD_HOME"], os.environ["_AGENTOPS_TEST_CHECKOUT"])
        redirect_system_defaults(root)
    except Exception:
        # Python normally prints and ignores sitecustomize errors.
        os.write(2, b"AgentOps test child isolation failed.\n")
        os._exit(125)
