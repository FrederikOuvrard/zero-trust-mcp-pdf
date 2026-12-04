# Two page citations from the U.S. Constitution

[constitution-excerpts.pdf](constitution-excerpts.pdf) contains two short excerpts from Article I of the U.S. Constitution of 1787. The constitutional text is in the public domain. The PDF has been typeset for this example. Its page numbers refer to these two pages. [Original transcript, U.S. National Archives](https://www.archives.gov/founding-docs/constitution-transcript)

The [Windows quickstart](../../README.md#try-two-citations-on-windows) indexes the supplied PDF and verifies both results. To check them interactively in the sample server, use the following two tools. Run each query with `search_corpus`, then pass the returned `citation.citation_id` to `get_passage` as `passage_id`. The citation should identify the PDF page shown below, and the retrieved passage should contain the indicated words in order. Treat line breaks as spaces when comparing the text.

| Search query | Expected PDF page | Source provision | Words to verify |
| --- | ---: | --- | --- |
| `bankruptcies` | 1 | Article I, section 8, clause 4 | uniform Laws on the subject of Bankruptcies throughout the United States |
| `obligation` | 2 | Article I, section 10, clause 1 | Law impairing the Obligation of Contracts |

The `pdf_page_number` field uses one-based numbering. Use the passage ID returned by your own index. The SHA-256 digest of the distributed PDF is `999f82bad948eb6b83f9e4e9e47dc52907fabcd2e2f072808cb68a4973dcb8af`.
