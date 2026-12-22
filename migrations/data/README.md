# BookManager KDC 6 seed provenance

`kdc6_20261217.csv` is a frozen code/name/parent projection of the National
Library of Korea (국립중앙도서관) KDC 6 tree, not a transcription of the KDC book.

- Official [KDC browsing service](https://lod.nl.go.kr/home/application/kdcapp.do).
- Source JSON: [KDC edition 6 tree](https://lod.nl.go.kr/home/application/categoryData.do?kdc=e6).
  The edition selector and its public script use `e6` for edition 6.
- [NLK LOD service guide](https://www.nl.go.kr/NL/contents/N11000000000.do)
  describes the edition 6 tree and reuse of exported LOD data in other
  programs/services.
- [NLK LOD dataset usage notice](https://lod.nl.go.kr/home/dataset/datadownload.do)
  specifies KOGL type 1 and CC0 1.0 conditions for its downloadable LOD
  datasets. The tree endpoint itself has no separate license notice; this
  snapshot uses only factual category codes, labels and hierarchy with
  attribution, not the underlying classification publication or book metadata.
- Reference for edition and scope: [MCST public KDC 6 summary and outline
  tables](https://www.mcst.go.kr/slibrary/helper/data/1240?currentPage=1&type=%EC%9A%B4%EC%98%81).

The source tree contains 994 nodes at depths 1–3 (10, 97, 887 respectively).
Groups repeat their code at the next depth(s). Collapsing these structural
duplicates yields 887 unique assigned three-digit codes: 10 main classes,
87 divisions, and 790 sections. Duplicate nodes agreed on their labels and
their normalized parent. No labels were synthesized; unused numbers (113)
are excluded, as are decimal extensions. Root codes have no parent; other
codes have their immediate division or main-class code as parent. The
normalized tree was checked against those relationships before snapshotting.
Preserve leading zeros and UTF-8 encoding.

Revision `20261217_0026` reads this immutable snapshot locally, without
requiring network access. Existing code rows are not renamed or reactivated.
If a stored code has a conflicting parent, the migration aborts for review.
For future editions or corrections, add a new reviewed snapshot/revision
rather than editing this historical seed.
