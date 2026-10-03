"""Scheduled background jobs.

Nothing here defines a task; the tasks live in `jobs.tasks`. This package holds
the pieces several of them need: the Redis lock, the alerting channels, the
cache-backed run status, and the schedule definition.
"""
