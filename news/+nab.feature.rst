Add ``--use-feature=nab`` to try pip's experimental dependency resolver.

If pip stops with ``resolution-too-deep``, try running
``python -m pip install --use-feature=nab -r requirements.txt``.
The new resolver may choose different compatible versions.
