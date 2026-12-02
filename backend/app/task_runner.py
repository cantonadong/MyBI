"""Detached runner for one scheduled-task run: `main()` reads the task id and lease token from argv."""
import sys


def main():
    from .api.scheduled_queries import execute_claimed
    execute_claimed(sys.argv[1], sys.argv[2])


if __name__ == '__main__':
    main()
