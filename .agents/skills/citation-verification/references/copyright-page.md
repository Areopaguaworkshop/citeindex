# Copyright and colophon page sweep

## What the page is called

- CJK: 版权页 / 版權頁, 图书在版编目 (CIP) 数据, 出版说明, 刊记 / 刊記, 牌记 / 牌記, 书末题记
- Western: copyright page, imprint page, colophon, verso of the title page

## Markers (score one per hit)

CJK: 图书在版编目, CIP, 版权, 版權, 版权所有, 出版发行, 出版發行, 版次, 印次,
开本 / 開本, 字数 / 字數, 定价 / 定價, ISBN, 第1版, 印刷, 印数 / 印數, 统一书号

Western: ©, copyright, all rights reserved, ISBN, Library of Congress, CIP,
printed in, first published, reprinted, edition, publisher, imprint

## Where to look

- last 10 pages: Chinese books often print 版权页 at the end
- first 10 pages: modern reprints put it on the verso of the title page
- any page with two or more markers

A page with one marker and no person, date, publisher or ISBN is not enough;
keep looking.

## CJK credit grammar

- `〔清〕郭慶藩撰` → author 郭慶藩
- `王孝魚點校` → editor 王孝魚
- `某某編` / `某某輯` → editor; `某某譯` → translator
- `清/明/宋/元/唐/漢/魏/晉/隋/民國` before a name is a dynasty qualifier, not part of the name
- a bare role block (`點校`) takes the nearest name-shaped block above it in the same column
- `主編` at the end of a line names the chief editor; a masthead listing several roles is not a single credit

## Dates

- `宣統元年七月`, `光緒三十四年`, `民國二十五年` are reign dates. Convert only when
  the mapping is certain, and keep the printed form in `reason`.
- `1961年7月第1版` is the edition year; `1985年8月北京第4次印刷` is a reprint, not a
  new edition.
- Western: `© 1961`, `First published 1961`, `Reprinted 1985`; prefer the first
  publication date for `issued`, and put a reprint in `note` only when it matters.

## Evidence and locator

Copy `block_id`, `physical_page_index`, `char_start`, `char_end`, and
`printed_page_label` from `source_blocks.json` when the block already carries
them. Otherwise compute the offsets exactly as the validator does:

```
char_start = block_text.find(quote)
char_end = char_start + len(quote)
```

The quote must be an exact substring of that block. Do not invent or approximate
offsets: the repair path re-runs `validate_block_evidence` and rejects a locator
that does not reproduce exactly.

When the same credit appears on both the title page and the copyright page,
prefer the title page for names and the copyright page for edition, printing,
ISBN and publisher place. Record one proposal per field.
