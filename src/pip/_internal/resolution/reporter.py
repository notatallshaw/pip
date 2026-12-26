from logging import getLogger

logger = getLogger(__name__)

_MESSAGES = {
    2: (
        "pip is looking at multiple versions of {package_name} to "
        "determine which version is compatible with other "
        "requirements. This could take a while."
    ),
    8: (
        "pip is still looking at multiple versions of {package_name} to "
        "determine which version is compatible with other "
        "requirements. This could take a while."
    ),
    13: (
        "This is taking longer than usual. You might need to provide "
        "the dependency resolver with stricter constraints to reduce "
        "runtime. See https://pip.pypa.io/warnings/backtracking for "
        "guidance. If you want to abort this run, press Ctrl + C."
    ),
}


def report_backtracking(package: str, count: int) -> None:
    message = _MESSAGES.get(count)
    if message is not None:
        logger.info("INFO: %s", message.format(package_name=package))
