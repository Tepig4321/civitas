# Offline Alpine fixture

`block-v1/` is an explicitly marked test dataset derived from the completed Alpine county build. Source URLs and checksums are recorded in its manifest. It preserves the real precinct/block-group geometry, all 202 original block count rows and two audited presidential contests (2020/2024). `source-counts.json` separately snapshots the official block counts and original legacy parent IDs used as validation truth.

Use `npm run test:fixture:refresh` to deliberately regenerate it, then review and commit the diff. Normal setup and tests never regenerate it. It is copied only into temporary test web directories and cannot pass release validation.

## Multistate city boundaries

`geometry/city-boundaries.json` contains five Los Angeles County block pieces from the [v0.7.0 Windows release](https://github.com/Tepig4321/civitas/releases/tag/v0.7.0). For each piece, the corresponding Lancaster or Palmdale path from the same release is clipped to the piece's bounding box plus a 0.01 map-unit margin. The expected fraction is the intersection area using the full city outline divided by the input polygon area. These cases previously painted or skipped the entire piece.
