"""Shared pagination limits and cursor grammar for background task receipts."""

TASK_LIST_MAX = 100
TASK_LIST_DEFAULT_PAGE = 25
TASK_LIST_CURSOR = r"v1\.[0-9a-f]{16}\.[0-9a-f]{32}"
