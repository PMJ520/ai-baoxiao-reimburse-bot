"""在最后一次保存后向 XLSX 注入 PDF 原件对象；保留现有 ZIP 部件（含 WPS 截图）。"""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import posixpath
import tempfile
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image, ImageDraw

from .ole_package import pack_pdf, unpack_pdf

S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
P = 'http://schemas.openxmlformats.org/package/2006/relationships'
C = 'http://schemas.openxmlformats.org/package/2006/content-types'
D = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
M = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
X14 = 'http://schemas.microsoft.com/office/spreadsheetml/2009/9/main'
V = 'urn:schemas-microsoft-com:vml'
O = 'urn:schemas-microsoft-com:office:office'
X = 'urn:schemas-microsoft-com:office:excel'
A14 = 'http://schemas.microsoft.com/office/drawing/2010/main'
for prefix, ns in [('', S), ('r', R), ('xdr', D), ('a', A), ('mc', M), ('v', V), ('o', O), ('x', X), ('a14', A14)]:
    ET.register_namespace(prefix, ns)


@dataclass(frozen=True)
class PdfObject:
    document_id: int
    filename: str
    path: Path
    role: str
    rows: tuple[int, ...]
    group: str = '发票'


def _xml(node):
    return ET.tostring(node, encoding='utf-8', xml_declaration=True)


def _relation(root, kind, target):
    used = {child.get('Id') for child in root}
    n = 1
    while f'rId{n}' in used:
        n += 1
    rid = f'rId{n}'
    ET.SubElement(root, f'{{{P}}}Relationship', Id=rid, Type=R + '/' + kind, Target=target)
    return rid


def _part(parts, folder, stem, extension):
    n = 1
    while f'{folder}/{stem}{n}.{extension}' in parts:
        n += 1
    name = f'{folder}/{stem}{n}.{extension}'
    parts[name] = b''  # 为同次导出后续对象预留编号。
    return name


def _content_type(root, path, value):
    name = '/' + path
    if not any(child.get('PartName') == name for child in root):
        ET.SubElement(root, f'{{{C}}}Override', PartName=name, ContentType=value)


def _marker(parent, namespace, tag, row, dx=0, dy=0):
    marker = ET.SubElement(parent, f'{{{namespace}}}{tag}')
    for key, value in [('col', 4), ('colOff', dx), ('row', row), ('rowOff', dy)]:
        ET.SubElement(marker, f'{{{D}}}{key}').text = str(value)


def _icon():
    # 仅绘制通用文件图标，不读取或渲染任何 PDF 页面。
    image = Image.new('RGBA', (80, 80), 'white')
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((12, 4, 67, 74), radius=5, fill='#C63434')
    draw.rectangle((21, 13, 58, 44), fill='white')
    draw.text((27, 52), 'PDF', fill='white')
    out = BytesIO()
    image.save(out, format='PNG')
    return out.getvalue()


def _row_label(rows):
    ranges = []
    for row in sorted(set(rows)):
        if ranges and row == ranges[-1][1] + 1:
            ranges[-1][1] = row
        else:
            ranges.append([row, row])
    return '、'.join(str(start) if start == end else f'{start}–{end}' for start, end in ranges)


def _styles(parts):
    """只追加附件页所需样式，不改变原有单元格使用的样式编号。"""
    root = ET.fromstring(parts['xl/styles.xml'])
    fonts = root.find(f'{{{S}}}fonts')
    font_id = len(fonts)
    for header in (False, True):
        font = ET.SubElement(fonts, f'{{{S}}}font')
        ET.SubElement(font, f'{{{S}}}name', val='微软雅黑')
        ET.SubElement(font, f'{{{S}}}sz', val='11')
        ET.SubElement(font, f'{{{S}}}color', rgb='FFFFFFFF' if header else 'FF222222')
        if header:
            ET.SubElement(font, f'{{{S}}}b')
    fills = root.find(f'{{{S}}}fills')
    fill_id = len(fills)
    pattern = ET.SubElement(ET.SubElement(fills, f'{{{S}}}fill'), f'{{{S}}}patternFill', patternType='solid')
    ET.SubElement(pattern, f'{{{S}}}fgColor', rgb='FF305496')
    ET.SubElement(pattern, f'{{{S}}}bgColor', indexed='64')
    borders = root.find(f'{{{S}}}borders')
    border_id = len(borders)
    border = ET.SubElement(borders, f'{{{S}}}border')
    for side in ('left', 'right', 'top', 'bottom'):
        ET.SubElement(ET.SubElement(border, f'{{{S}}}{side}', style='thin'), f'{{{S}}}color', rgb='FFBFBFBF')
    xfs = root.find(f'{{{S}}}cellXfs')
    body_id = len(xfs)
    for header in (False, True):
        xf = ET.SubElement(xfs, f'{{{S}}}xf', numFmtId='0', fontId=str(font_id + int(header)),
                           fillId=str(fill_id if header else 0), borderId=str(border_id), xfId='0',
                           applyFont='1', applyFill='1', applyBorder='1', applyAlignment='1')
        ET.SubElement(xf, f'{{{S}}}alignment', horizontal='center' if header else 'left',
                      vertical='center', wrapText='1')
    for collection in (fonts, fills, borders, xfs):
        collection.set('count', str(len(collection)))
    parts['xl/styles.xml'] = _xml(root)
    return body_id, body_id + 1


def _sheet(documents, styles):
    root = ET.Element(f'{{{S}}}worksheet', {'xmlns:x14': X14, f'{{{M}}}Ignorable': 'x14'})
    ET.SubElement(root, f'{{{S}}}dimension', ref=f'A1:F{len(documents)+1}')
    views = ET.SubElement(root, f'{{{S}}}sheetViews')
    view = ET.SubElement(views, f'{{{S}}}sheetView', workbookViewId='0', showGridLines='0')
    ET.SubElement(view, f'{{{S}}}pane', ySplit='1', topLeftCell='A2', activePane='bottomLeft', state='frozen')
    ET.SubElement(view, f'{{{S}}}selection', pane='bottomLeft', activeCell='A2', sqref='A2')
    cols = ET.SubElement(root, f'{{{S}}}cols')
    for col, width in enumerate([10, 44, 16, 20, 19, 70], 1):
        attributes = dict(min=str(col), max=str(col), width=str(width), customWidth='1')
        if col == 6:
            attributes['hidden'] = '1'
        ET.SubElement(cols, f'{{{S}}}col', attributes)
    data = ET.SubElement(root, f'{{{S}}}sheetData')
    values = [['文件ID', '原始文件名', '用途', '对应费用行', '双击打开 PDF', '原件 SHA256']]
    values += [[str(doc.document_id), doc.filename, doc.role, _row_label(doc.rows), '', digest]
               for doc, digest in documents]
    for index, row_values in enumerate(values, 1):
        row = ET.SubElement(data, f'{{{S}}}row', r=str(index), ht='28' if index == 1 else '70', customHeight='1')
        for col, value in enumerate(row_values):
            cell = ET.SubElement(row, f'{{{S}}}c', r=f'{chr(65+col)}{index}', t='inlineStr',
                                 s=str(styles[1 if index == 1 else 0]))
            text = ET.SubElement(cell, f'{{{S}}}is')
            ET.SubElement(text, f'{{{S}}}t').text = value
    return root


def _vml_shape(root, shape_id, row, icon_rid):
    shape = ET.SubElement(root, f'{{{V}}}shape', {
        'id': f'_x0000_s{shape_id}', 'type': '#_x0000_t75', f'{{{O}}}ole': '',
        'style': f'position:absolute;margin-left:493.5pt;margin-top:{34+(row-1)*70}pt;width:48pt;height:48pt;z-index:1'})
    ET.SubElement(shape, f'{{{V}}}imagedata', {f'{{{O}}}relid': icon_rid, f'{{{O}}}title': 'PDF'})
    ET.SubElement(shape, f'{{{O}}}lock', {f'{{{V}}}ext': 'edit', 'aspectratio': 't'})
    client = ET.SubElement(shape, f'{{{X}}}ClientData', ObjectType='Pict')
    ET.SubElement(client, f'{{{X}}}MoveWithCells')
    ET.SubElement(client, f'{{{X}}}Anchor').text = f'4, 8, {row}, 8, 4, 72, {row}, 72'
    ET.SubElement(client, f'{{{X}}}AutoFill').text = 'False'


def _drawing_shape(root, shape_id, row, icon_rid, filename):
    """DrawingML 的对象外框与旧版 VML 使用同一个 shapeId，支持现代客户端定位。"""
    anchor = ET.SubElement(root, f'{{{D}}}twoCellAnchor', editAs='oneCell')
    _marker(anchor, D, 'from', row, 76200, 76200)
    _marker(anchor, D, 'to', row, 685800, 685800)
    shape = ET.SubElement(anchor, f'{{{D}}}sp')
    nv = ET.SubElement(shape, f'{{{D}}}nvSpPr')
    prop = ET.SubElement(nv, f'{{{D}}}cNvPr', id=str(shape_id), name=f'PDF {shape_id}', descr=filename)
    ext = ET.SubElement(ET.SubElement(prop, f'{{{A}}}extLst'), f'{{{A}}}ext',
                        uri='{63B3BB69-23CF-44E3-9099-C40C66FF867C}')
    ET.SubElement(ext, f'{{{A14}}}compatExt', spid=f'_x0000_s{shape_id}')
    ET.SubElement(nv, f'{{{D}}}cNvSpPr')
    sp = ET.SubElement(shape, f'{{{D}}}spPr')
    transform = ET.SubElement(sp, f'{{{A}}}xfrm')
    ET.SubElement(transform, f'{{{A}}}off', x='6267450', y=str(355600 + (row - 1) * 889000 + 76200))
    ET.SubElement(transform, f'{{{A}}}ext', cx='609600', cy='609600')
    ET.SubElement(ET.SubElement(sp, f'{{{A}}}prstGeom', prst='rect'), f'{{{A}}}avLst')
    fill = ET.SubElement(sp, f'{{{A}}}blipFill')
    ET.SubElement(fill, f'{{{A}}}blip', {f'{{{R}}}embed': icon_rid})
    ET.SubElement(ET.SubElement(fill, f'{{{A}}}stretch'), f'{{{A}}}fillRect')
    ET.SubElement(anchor, f'{{{D}}}clientData')


def embed_pdfs(path, documents):
    """返回嵌入索引；原件缺失或文件头无效时失败，不生成缺少附件的表格。"""
    if not documents:
        return []
    path = Path(path)
    records = []
    for doc in documents:
        if doc.path.suffix.lower() != '.pdf':
            raise ValueError(f'文件 #{doc.document_id} 不是 PDF')
        try:
            payload = doc.path.read_bytes()
        except OSError as exc:
            raise ValueError(f'PDF 原件 #{doc.document_id} 缺失或无法读取：{doc.filename}') from exc
        try:
            wrapped = pack_pdf(payload, f'document-{doc.document_id}.pdf')
        except ValueError as exc:
            raise ValueError(f'PDF 原件 #{doc.document_id} 无法嵌入：{doc.filename}；{exc}') from exc
        records.append((doc, sha256(payload).hexdigest(), wrapped))
    with zipfile.ZipFile(path) as source:
        if len(source.namelist()) != len(set(source.namelist())):
            raise ValueError('工作簿包含重复 ZIP 部件')
        parts = {entry.filename: source.read(entry) for entry in source.infolist()}
    workbook = ET.fromstring(parts['xl/workbook.xml'])
    sheets = workbook.find(f'{{{S}}}sheets')
    wb_rels = ET.fromstring(parts['xl/_rels/workbook.xml.rels'])
    content_types = ET.fromstring(parts['[Content_Types].xml'])
    icon_path = _part(parts, 'xl/media', 'expensePdfIcon', 'png')
    parts[icon_path] = _icon()
    _content_type(content_types, icon_path, 'image/png')
    groups = {}
    for record in records:
        groups.setdefault(record[0].group, []).append(record)
    # 兼容自定义模版中已有的对象/批注，不能复用其旧版形状编号。
    used_ids = []
    for key, blob in parts.items():
        if key.endswith(('.xml', '.vml')) and key.startswith('xl/'):
            node = ET.fromstring(blob)
            for child in node.iter():
                sid = child.get('shapeId') or child.get('id', '').removeprefix('_x0000_s')
                if sid.isdigit():
                    used_ids.append(int(sid))
    result, shape_id = [], max([1024, *used_ids]) + 1
    styles = _styles(parts)
    for group, members in groups.items():
        existing = next((sheet for sheet in sheets if sheet.get('name') == group), None)
        sheet_path = None
        if existing is not None:
            relation = next(child for child in wb_rels if child.get('Id') == existing.get(f'{{{R}}}id'))
            target = relation.get('Target')
            candidate = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
            root = ET.fromstring(parts[candidate])
            occupied = any(node.tag in (f'{{{S}}}v', f'{{{S}}}is', f'{{{S}}}f', f'{{{S}}}drawing',
                                       f'{{{S}}}legacyDrawing', f'{{{S}}}oleObjects') for node in root.iter())
            if not occupied:
                sheet_path = candidate
        if sheet_path is None:
            names = {sheet.get('name') for sheet in sheets}
            name = group if group not in names else group + '原件'
            index = 2
            while name in names:
                name = group + f'原件{index}'
                index += 1
            sheet_path = _part(parts, 'xl/worksheets', 'expensePdfSheet', 'xml')
            rid = _relation(wb_rels, 'worksheet', sheet_path.removeprefix('xl/'))
            sid = max(int(sheet.get('sheetId')) for sheet in sheets) + 1
            ET.SubElement(sheets, f'{{{S}}}sheet', {'name': name, 'sheetId': str(sid), f'{{{R}}}id': rid})
        else:
            name = group
        root = _sheet([(doc, digest) for doc, digest, _ in members], styles)
        rels = ET.Element(f'{{{P}}}Relationships')
        drawing_path = _part(parts, 'xl/drawings', 'expensePdfDrawing', 'xml')
        drawing_rid = _relation(rels, 'drawing', '../drawings/' + Path(drawing_path).name)
        ET.SubElement(root, f'{{{S}}}drawing', {f'{{{R}}}id': drawing_rid})
        drawing = ET.Element(f'{{{D}}}wsDr')
        drawing_rels = ET.Element(f'{{{P}}}Relationships')
        drawing_icon_rid = _relation(drawing_rels, 'image', '../media/' + Path(icon_path).name)
        vml_path = _part(parts, 'xl/drawings', 'expensePdfVml', 'vml')
        vml_rid = _relation(rels, 'vmlDrawing', '../drawings/' + Path(vml_path).name)
        ET.SubElement(root, f'{{{S}}}legacyDrawing', {f'{{{R}}}id': vml_rid})
        objects = ET.SubElement(root, f'{{{S}}}oleObjects')
        icon_rid = _relation(rels, 'image', '../media/' + Path(icon_path).name)
        vml = ET.Element('xml')
        shape_type = ET.SubElement(vml, f'{{{V}}}shapetype', {'id': '_x0000_t75', 'coordsize': '21600,21600',
                        f'{{{O}}}spt': '75', 'path': 'm0,0l21600,0,21600,21600,0,21600xe', 'filled': 'f', 'stroked': 'f'})
        ET.SubElement(shape_type, f'{{{V}}}path', {f'{{{O}}}connecttype': 'rect'})
        for row, (doc, digest, wrapped) in enumerate(members, 1):
            part = _part(parts, 'xl/embeddings', 'expensePdfOle', 'bin')
            parts[part] = wrapped
            rid = _relation(rels, 'oleObject', '../embeddings/' + Path(part).name)
            attrs = {'progId': 'Package', 'dvAspect': 'DVASPECT_ICON', 'shapeId': str(shape_id), f'{{{R}}}id': rid}
            alternate = ET.SubElement(objects, f'{{{M}}}AlternateContent')
            choice = ET.SubElement(alternate, f'{{{M}}}Choice', Requires='x14')
            obj = ET.SubElement(choice, f'{{{S}}}oleObject', attrs)
            prop = ET.SubElement(obj, f'{{{S}}}objectPr', {'defaultSize': '0', 'autoPict': '0',
                    'altText': doc.filename, f'{{{R}}}id': icon_rid})
            anchor = ET.SubElement(prop, f'{{{S}}}anchor', moveWithCells='1')
            _marker(anchor, S, 'from', row, 76200, 76200)
            _marker(anchor, S, 'to', row, 685800, 685800)
            ET.SubElement(ET.SubElement(alternate, f'{{{M}}}Fallback'), f'{{{S}}}oleObject', attrs)
            _vml_shape(vml, shape_id, row, 'rId1')
            _drawing_shape(drawing, shape_id, row, drawing_icon_rid, doc.filename)
            _content_type(content_types, part, 'application/vnd.openxmlformats-officedocument.oleObject')
            result.append({'document_id': doc.document_id, 'filename': doc.filename, 'sheet': name,
                           'part': part, 'sha256': digest, 'rows': list(doc.rows), 'role': doc.role})
            shape_id += 1
        vml_rels = ET.Element(f'{{{P}}}Relationships')
        _relation(vml_rels, 'image', '../media/' + Path(icon_path).name)
        parts[vml_path] = _xml(vml)
        parts[drawing_path] = _xml(drawing)
        parts[posixpath.dirname(drawing_path) + '/_rels/' + Path(drawing_path).name + '.rels'] = _xml(drawing_rels)
        parts[posixpath.dirname(vml_path) + '/_rels/' + Path(vml_path).name + '.rels'] = _xml(vml_rels)
        parts[sheet_path] = _xml(root)
        parts[posixpath.dirname(sheet_path) + '/_rels/' + Path(sheet_path).name + '.rels'] = _xml(rels)
        _content_type(content_types, sheet_path, 'application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml')
        _content_type(content_types, vml_path, 'application/vnd.openxmlformats-officedocument.vmlDrawing')
        _content_type(content_types, drawing_path, 'application/vnd.openxmlformats-officedocument.drawing+xml')
    parts['xl/workbook.xml'] = _xml(workbook)
    parts['xl/_rels/workbook.xml.rels'] = _xml(wb_rels)
    parts['[Content_Types].xml'] = _xml(content_types)
    fd, temporary = tempfile.mkstemp(prefix='.pdf-objects-', suffix='.xlsx', dir=path.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as output:
            for key, value in parts.items():
                output.writestr(key, value)
        with zipfile.ZipFile(temporary) as check:
            if check.testzip():
                raise ValueError('嵌入 PDF 后的工作簿校验失败')
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return result


def repair_workbook(source, output):
    """另存修复本程序旧版 PDF 对象，其他 ZIP 部件原样保留，不修改原表。"""
    source, output = Path(source), Path(output)
    if source.resolve() == output.resolve():
        raise ValueError('修复必须另存新文件，不能覆盖原表')
    repaired = 0
    # 使用独占创建，避免覆盖之前的文件；任何异常都清理未完成输出。
    with zipfile.ZipFile(source) as archive:
        comment = archive.comment
        if len(archive.namelist()) != len(set(archive.namelist())):
            raise ValueError('工作簿包含重复 ZIP 部件，不能自动修复')
        entries = []
        for entry in archive.infolist():
            data = archive.read(entry)
            if (entry.filename.startswith('xl/embeddings/expensePdfOle')
                    and entry.filename.endswith('.bin')):
                try:
                    unpack_pdf(data)
                except ValueError:
                    name, original = unpack_pdf(data, allow_legacy=True)
                    data = pack_pdf(original, name)
                    repaired += 1
            entries.append((entry, data))
    if not repaired:
        raise ValueError('未发现本程序旧版格式的 PDF 对象，无需修复')
    created = False
    try:
        with output.open('xb') as destination:
            created = True
            with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as archive:
                archive.comment = comment
                for entry, data in entries:
                    archive.writestr(entry, data)
        with zipfile.ZipFile(output) as check:
            if check.testzip():
                raise ValueError('修复后的工作簿校验失败')
    except Exception:
        if created:
            output.unlink(missing_ok=True)
        raise
    return repaired
