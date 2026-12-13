(SSL Certificate Verification)=

# HTTPS Certificates

```{versionadded} 1.3

```

By default, pip will perform SSL certificate verification for network
connections it makes over HTTPS. These serve to prevent man-in-the-middle
attacks against package downloads.

## Using a specific certificate store

Use `--cert` or `PIP_CERT` to replace the default roots with a PEM bundle or
an OpenSSL hashed certificate directory. pip's certificate setting takes
precedence over `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE`. Include every CA
you need for your package indexes and HTTPS proxy.

If you need a specific certificate bundle, you can download the
[Mozilla CA bundle provided by the curl project](https://curl.se/docs/caextract.html).

## Using system certificate stores

```{versionadded} 24.2

```

```{note}
Versions of pip prior to v24.2 did not use system certificates by default.
To use system certificates with pip v22.2 or later, you must opt-in using the `--use-feature=truststore` CLI flag.
```

pip uses your system's trusted certificates through {pypi}`truststore`.
Update your system certificates if a server you trust no longer verifies.

```{versionchanged} 27.0
pip no longer trusts the bundled {pypi}`certifi` certificates alongside
system certificates by default. To restore the previous behavior, use
`--use-deprecated=mixed-certs`.
```

Some minimal Linux images have no CA certificates. If pip detects an empty
OpenSSL store, it warns and uses certifi. Install your distribution's
`ca-certificates` package to use system certificates. pip skips this check
when you supply a CA file or directory, even if it is empty. Setting
`SSL_CERT_FILE` or `SSL_CERT_DIR` also disables the empty-store check.
A failed certificate check never triggers a retry with certifi.

If truststore is unavailable and you haven't configured any CA paths, pip
warns and uses certifi. To opt out of system certificates, pass
`--use-deprecated=legacy-certs`. Choose only one of the two certificate modes.

If you encounter a TLS/SSL error when using the `truststore` feature you should
open an issue on the [truststore GitHub issue tracker] instead of pip's issue
tracker. The maintainers of truststore will help diagnose and fix the issue.

[truststore github issue tracker]:
  https://github.com/sethmlarson/truststore/issues
