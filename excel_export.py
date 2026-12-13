# -*- coding: utf-8 -*-
"""极简 .xlsx 导出工具（仅使用标准库：zipfile + XML）。

不依赖任何第三方库（openpyxl/xlsxwriter 等），以满足构建脚本
`requirements-build.txt` 不新增依赖的约束。

所有单元格均以 inlineStr 文本写入：
- 订单号等 18~19 位长数字不会被 Excel 当成数值导致精度丢失；
- 地址中的换行、特殊字符按 XML 规则转义，非法控制字符会先剔除。

用法::

    from excel_export import write_xlsx
    write_xlsx("/path/to/out.xlsx", ["列1", "列2"], [("a", "b"), ...])
"""

import re
import zipfile
from xml.sax.saxutils import escape

# XML 1.0 不允许的控制字符（保留 \t \n \r）
_INVALID_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

_CONTENT_TYPES = (
    _XML_HEAD
    + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '</Types>'
)

_ROOT_RELS = (
    _XML_HEAD
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    '</Relationships>'
)

_WORKBOOK_RELS = (
    _XML_HEAD
    + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
    'Target="worksheets/sheet1.xml"/>'
    '</Relationships>'
)


def _col_letter(idx: int) -> str:
    """把 1 起的列序号转为 Excel 列字母（1->A, 27->AA）。"""
    s = ""
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        s = chr(65 + rem) + s
    return s


def _clean(value) -> str:
    if value is None:
        return ""
    return _INVALID_XML_CHARS.sub("", str(value))


def _cell_xml(col_idx: int, row_idx: int, value) -> str:
    ref = f"{_col_letter(col_idx)}{row_idx}"
    text = escape(_clean(value))
    return (f'<c r="{ref}" t="inlineStr"><is>'
            f'<t xml:space="preserve">{text}</t></is></c>')


def _sheet_xml(headers, rows) -> str:
    out = [_XML_HEAD,
           '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
           "<sheetData>"]
    # 表头
    out.append('<row r="1">')
    for ci, h in enumerate(headers, 1):
        out.append(_cell_xml(ci, 1, h))
    out.append("</row>")
    # 数据行
    for ri, row in enumerate(rows, 2):
        out.append(f'<row r="{ri}">')
        for ci, value in enumerate(row, 1):
            out.append(_cell_xml(ci, ri, value))
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def _workbook_xml(sheet_name: str) -> str:
    safe = escape(_clean(sheet_name) or "Sheet1")
    return (_XML_HEAD
            + '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
              'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            + f'<sheets><sheet name="{safe}" sheetId="1" r:id="rId1"/></sheets>'
            + '</workbook>')


def write_xlsx(path: str, headers, rows, sheet_name: str = "Sheet1") -> str:
    """把表头与数据写入 .xlsx 文件，返回文件路径。

    headers: 可迭代的列名序列；
    rows:    可迭代的行，每行元素按 headers 顺序排列，将统一按文本写入。
    """
    headers = list(headers or [])
    rows = [list(r) for r in (rows or [])]
    sheet = _sheet_xml(headers, rows)
    workbook = _workbook_xml(sheet_name)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _ROOT_RELS)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", _WORKBOOK_RELS)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return path
