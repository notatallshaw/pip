"""
Contains command classes which may interact with an index / the network.

Unlike its sister module, req_command, this module still uses lazy imports
so commands which don't always hit the network (e.g. list w/o --outdated or
--uptodate) don't need waste time importing PipSession and friends.
"""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import re
import sys
from collections.abc import Iterator
from functools import lru_cache
from optparse import Values
from typing import TYPE_CHECKING

from pip._vendor import certifi

from pip._internal.cli import cmdoptions
from pip._internal.cli.base_command import Command
from pip._internal.cli.command_context import CommandContextMixIn
from pip._internal.exceptions import CommandError

if TYPE_CHECKING:
    from ssl import SSLContext

    from pip._vendor.packaging.utils import NormalizedName

    from pip._internal.network.session import PipSession
    from pip._internal.self_outdated_check import UpgradePrompt

logger = logging.getLogger(__name__)


def _has_openssl_ca_source(cafile: str, capath: str) -> bool:
    """Check the original paths because Python filters out inaccessible locations."""
    # A default file can be empty because all roots were removed.
    if cafile:
        try:
            os.stat(cafile)
        except FileNotFoundError:
            pass
        else:
            return True

    if not capath:
        return False

    try:
        names = os.listdir(capath)
    except FileNotFoundError:
        return False

    # Directory lookups are lazy. OpenSSL 3.0 also scans for hash entries
    # with nonzero suffixes, even if the sequence has no hash.0.
    # https://github.com/openssl/openssl/blob/openssl-3.0.13/providers/implementations/storemgmt/file_store.c#L575-L634
    return any(re.fullmatch(r"[0-9a-fA-F]{8}\.r?[0-9]+", name) for name in names)


def _load_system_roots(ctx: SSLContext, proxy: SSLContext | None) -> bool:
    """Try truststore and then the runtime's own certificate loader."""
    import ssl

    # A memory BIO triggers truststore's search without contacting a server.
    # https://github.com/sethmlarson/truststore/blob/v0.10.5/src/truststore/_api.py#L173
    probe = ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="localhost")
    if probe.context.cert_store_stats()["x509"]:
        return True

    # GraalPy can load roots without CA paths. PyPy can report a missing
    # default file here, after we have ruled out a usable CA directory.
    with contextlib.suppress(FileNotFoundError):
        ctx.load_default_certs()
    if not probe.context.cert_store_stats()["x509"]:
        return False

    if proxy is not None:
        proxy.load_default_certs()
    return True


def _system_store_is_empty(ctx: SSLContext, proxy: SSLContext | None) -> bool:
    """Only add bundled roots if we find no system certificates."""
    import ssl

    if platform.system() in ("Windows", "Darwin"):
        # These backends verify against native stores outside OpenSSL.
        return False

    try:
        paths = ssl.get_default_verify_paths()
        if paths.cafile or _has_openssl_ca_source(
            paths.openssl_cafile, paths.openssl_capath
        ):
            return False

        return not _load_system_roots(ctx, proxy)
    except NotImplementedError:
        return False
    except OSError as error:
        logger.warning(
            "Could not inspect the system CA store (%s). "
            "Keeping system certificates only. Check access to the store "
            "or supply a bundle with --cert.",
            error,
        )
        return False


def _create_ssl_contexts(
    *, mixed: bool, client_cert: bool
) -> tuple[SSLContext | None, SSLContext | None]:
    """Choose roots once for the destination and its HTTPS proxy."""
    if sys.platform == "emscripten":
        # The browser handles TLS verification.
        return None, None

    try:
        import ssl
    except ImportError:
        logger.warning("Disabling truststore since ssl support is missing")
        return None, None

    # An empty file or directory can be an intentional restriction.
    explicit_paths = "SSL_CERT_FILE" in os.environ or "SSL_CERT_DIR" in os.environ

    try:
        from pip._vendor import truststore
    except ImportError:
        if explicit_paths and not mixed:
            logger.warning("Truststore is unavailable. Using OpenSSL's default paths.")
            proxy_context = ssl.create_default_context() if client_cert else None
            return ssl.create_default_context(), proxy_context

        logger.warning("Truststore is unavailable. Falling back to certifi.")
        return None, None

    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    # urllib3 loads the client identity into the destination context.
    # https://github.com/urllib3/urllib3/blob/2.8.0/src/urllib3/util/ssl_.py#L429-L433
    proxy = None
    if client_cert:
        proxy = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    if not mixed and not explicit_paths and _system_store_is_empty(context, proxy):
        logger.warning(
            "Could not load system CA certificates. Falling back to certifi, "
            "which may include CAs removed from your system. Check that your "
            "CA store is installed and readable, or supply a bundle with --cert."
        )
        mixed = True

    if mixed:
        context.load_verify_locations(certifi.where())
        if proxy is not None:
            proxy.load_verify_locations(certifi.where())

    return context, proxy


class SessionCommandMixin(CommandContextMixIn):
    """
    A class mixin for command classes needing _build_session().
    """

    def __init__(self) -> None:
        super().__init__()
        self._session: PipSession | None = None

        # Reuse contexts for the version check, but never across commands.
        self._get_ssl_contexts = lru_cache(maxsize=1)(_create_ssl_contexts)

    @classmethod
    def _get_index_urls(cls, options: Values) -> list[str] | None:
        """Return a list of index urls from user-provided options."""
        index_urls = []
        if not getattr(options, "no_index", False):
            url = getattr(options, "index_url", None)
            if url:
                index_urls.append(url)
        urls = getattr(options, "extra_index_urls", None)
        if urls:
            index_urls.extend(urls)
        # Return None rather than an empty list
        return index_urls or None

    def get_default_session(self, options: Values) -> PipSession:
        """Get a default-managed session."""
        if self._session is None:
            self._session = self.enter_context(self._build_session(options))
            # there's no type annotation on requests.Session, so it's
            # automatically ContextManager[Any] and self._session becomes Any,
            # then https://github.com/python/mypy/issues/7696 kicks in
            assert self._session is not None
        return self._session

    def _build_session(
        self,
        options: Values,
        retries: int | None = None,
        timeout: int | None = None,
    ) -> PipSession:
        from pip._internal.network.session import PipSession

        cache_dir = options.cache_dir
        assert not cache_dir or os.path.isabs(cache_dir)

        mode = cmdoptions.get_certificate_mode(options)
        if options.cert == "":
            raise CommandError("--cert requires a path to a CA bundle.")

        ca_bundle = options.cert
        if ca_bundle is None and options.proxy is None and not options.no_proxy_env:
            # Requests reads CA bundle environment variables only with trust_env.
            ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get(
                "CURL_CA_BUNDLE"
            )

        # A user-supplied CA bundle replaces the default roots.
        ssl_context = proxy_context = None
        if not ca_bundle and mode != "legacy-certs":
            ssl_context, proxy_context = self._get_ssl_contexts(
                mixed=mode == "mixed-certs", client_cert=bool(options.client_cert)
            )

        proxy_verify = ca_bundle or proxy_context or ssl_context or certifi.where()

        session = PipSession(
            cache=os.path.join(cache_dir, "http-v2") if cache_dir else None,
            retries=retries if retries is not None else options.retries,
            resume_retries=options.resume_retries,
            trusted_hosts=options.trusted_hosts,
            index_urls=self._get_index_urls(options),
            ssl_context=ssl_context,
            proxy_verify=proxy_verify,
            refresh_package=getattr(options, "refresh_package", set()),
        )

        if ca_bundle:
            session.verify = ca_bundle

        # Handle SSL client certificate
        if options.client_cert:
            session.cert = options.client_cert

        # Handle timeouts
        if options.timeout or timeout:
            session.timeout = timeout if timeout is not None else options.timeout

        # An explicit --proxy (including "" to disable proxying) or --no-proxy-env
        # makes the session ignore environment proxies; unset --proxy is None.
        if options.proxy is not None or options.no_proxy_env:
            if options.proxy:
                session.proxies = {
                    "http": options.proxy,
                    "https": options.proxy,
                }
            session.trust_env = False
            # Keep "" so an empty --proxy reaches build subprocesses.
            session.pip_proxy = options.proxy
            session.pip_no_proxy_env = options.no_proxy_env

        # Determine if we can prompt the user for authentication or not
        session.auth.prompting = not options.no_input
        session.auth.keyring_provider = options.keyring_provider

        return session


def _pip_self_version_check_fetch(
    session: PipSession, options: Values
) -> UpgradePrompt | None:
    from pip._internal.self_outdated_check import pip_self_version_check_fetch

    return pip_self_version_check_fetch(session, options)


def _pip_self_version_check_emit(upgrade_prompt: UpgradePrompt | None) -> None:
    from pip._internal.self_outdated_check import pip_self_version_check_emit

    pip_self_version_check_emit(upgrade_prompt)


class IndexGroupCommand(Command, SessionCommandMixin):
    """
    Abstract base class for commands with the index_group options.

    This also corresponds to the commands that permit the pip version check.
    """

    def should_exclude_prerelease(
        self, options: Values, package_name: NormalizedName
    ) -> bool:
        """
        Determine if pre-releases should be excluded for a package.
        """
        # Check per-package release control settings
        if options.release_control:
            allow_prereleases = options.release_control.allows_prereleases(package_name)
            if allow_prereleases is True:
                return False  # Include pre-releases
            elif allow_prereleases is False:
                return True  # Exclude pre-releases

        # No specific setting: exclude prereleases by default
        return True

    @contextlib.contextmanager
    def pip_version_check(self, options: Values, args: list[str]) -> Iterator[None]:
        """
        Do the pip version check if not disabled.

        This overrides the default behavior of not doing the check.
        """
        # Make sure the index_group options are present.
        assert hasattr(options, "no_index")

        if options.disable_pip_version_check or options.no_index:
            yield
            return

        upgrade_prompt: UpgradePrompt | None = None
        try:
            session = self._build_session(
                options,
                retries=0,
                timeout=min(5, options.timeout),
            )
            with session:
                upgrade_prompt = _pip_self_version_check_fetch(session, options)
        except Exception:
            logger.warning("There was an error checking the latest version of pip.")
            logger.debug("See below for error", exc_info=True)

        try:
            yield
        finally:
            try:
                _pip_self_version_check_emit(upgrade_prompt)
            except Exception:
                logger.warning("There was an error checking the latest version of pip.")
                logger.debug("See below for error", exc_info=True)
