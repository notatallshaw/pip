Check hashes on every line that lists the same package.

If both a requirement and a constraint specify hashes, the file must match
at least one hash from each line. Reordering the lines no longer changes
whether pip accepts the file.
