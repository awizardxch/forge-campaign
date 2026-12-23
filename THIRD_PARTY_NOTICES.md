# Third-party notices

This repository is under the MIT License ([`LICENSE`](LICENSE)). It includes work by others:

**slot-machine**, by Mihai Dancaescu (yakuhito): https://github.com/Yakuhito/slot-machine

- `contracts/puzzles/upstream/` holds eight of its Rue sources, unedited, and `contracts/compiled/` holds
  puzzles built from them.
- `contracts/puzzles/flpcr/pinned_reserve_finalizer.rue` is its reserve finalizer with one change, described
  at the top of that file.

These are used under the MIT License, whose text and copyright notice are in
[`contracts/puzzles/upstream/LICENSE`](contracts/puzzles/upstream/LICENSE). slot-machine moved to the Prosperity
Public License on 2026-06-24. All eight files are byte-identical to the last commit under MIT,
`312c423d617438f0b09e1a341b890435f4b029af` (2026-06-17), and to `2d37ba1`, the commit CHIP-0050 references.
Anything taken from slot-machine after the change is under its new terms, so do not update these files from there
without checking them.
