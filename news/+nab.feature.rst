Use nab, pip's new dependency resolver, by default.

Pip can now resolve some combinations of packages that previously failed
with ``resolution-too-deep``. It may choose different compatible versions.
If you used ``--use-feature=nab``, remove that option from your commands.
