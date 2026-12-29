"""Run Helium's domain substitution on disjoint groups of files."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile


def apply(helium, tree):
    files = (helium / 'domain_substitution.list').read_text().splitlines()
    # Group aliases by inode, including on case-insensitive volumes. Preserve the
    # order of repeated entries so each gets the same timestamp adjustments.
    groups = {}
    for name in filter(None, files):
        try:
            info = (tree / name).lstat()
        except FileNotFoundError:
            groups.setdefault(name, (0, []))[1].append(name)  # Helium reports missing files.
        else:
            key = info.st_dev, info.st_ino
            groups.setdefault(key, (info.st_size, []))[1].append(name)

    # Spread the largest inputs across the four cores before assigning smaller files.
    batches = [[] for _ in range(4)]
    for i, (_, names) in enumerate(sorted(groups.values(), key=lambda item: -item[0])):
        batches[i % len(batches)].extend(names)

    with tempfile.TemporaryDirectory() as tmp:
        def run(index):
            listing = Path(tmp) / str(index)
            listing.write_text('\n'.join(batches[index]))
            subprocess.run([sys.executable, helium / 'utils/domain_substitution.py', 'apply',
                            '-r', helium / 'domain_regex.list', '-f', listing, tree], check=True)

        with ThreadPoolExecutor(max_workers=len(batches)) as pool:
            list(pool.map(run, (i for i, batch in enumerate(batches) if batch)))


if __name__ == '__main__':
    apply(Path(sys.argv[1]), Path(sys.argv[2]))
