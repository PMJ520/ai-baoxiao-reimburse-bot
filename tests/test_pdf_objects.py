"""检查 PDF 原件、OLE 容器和 OOXML 对象关联，不调用 Office 或转换 PDF 图片。"""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import posixpath
import struct
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

import olefile
import pdfplumber
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as XLImage
from PIL import Image

from app.pipeline import pdf_objects as PDF
from app.pipeline.ole_package import extract_pdf, pack_pdf
from app.pipeline.ledger import inject_cellimages
from pdf_fixture import pdf_bytes


class PdfObjectsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='expense-pdf-tests-')
        self.root = Path(self.tmp.name)
        self.xlsx = self.root / 'book.xlsx'
        self.original = self.root / 'original.pdf'
        self.raw = pdf_bytes(pages=3)
        self.original.write_bytes(self.raw)

    def tearDown(self):
        self.tmp.cleanup()

    def document(self, doc_id=1, **changes):
        values = dict(document_id=doc_id, filename='发票 & 行程「原件」.pdf', path=self.original,
                      role='发票', rows=(1, 3, 5), group='发票')
        values.update(changes)
        return PDF.PdfObject(**values)

    def workbook(self, occupied=False, screenshot=False):
        book = Workbook()
        book.active.title = '报销明细'
        book.active.append(['金额', '说明'])
        book.active.append([100, '原有数据'])
        sheet = book.create_sheet('发票')
        if occupied:
            sheet['A1'] = '自定义模版内容不能覆盖'
        if screenshot:
            image = self.root / 'shot.png'
            Image.new('RGB', (20, 30), 'blue').save(image)
            book.active.add_image(XLImage(BytesIO(image.read_bytes())), 'C2')
        book.save(self.xlsx)

    def test_native_payload_survives_mini_regular_and_difat_sector_chains(self):
        for padding in (0, 4096, 70000, 8000000):
            with self.subTest(padding=padding):
                raw = self.raw + b'\n%' + b'x' * padding
                blob = pack_pdf(raw, 'document-7.pdf')
                with olefile.OleFileIO(BytesIO(blob), raise_defects=olefile.DEFECT_INCORRECT) as ole:
                    self.assertEqual(ole.parsing_issues, [])
                    self.assertEqual(ole.root.clsid.replace('-', '').lower(), '0003000c00000000c000000000000046')
                    native = ole.openstream('\1Ole10Native').read()
                    self.assertEqual(struct.unpack_from('<I', native)[0], len(native) - 4)
                    self.assertIn(b'document-7.pdf\0', native)
                    self.assertTrue(native.endswith(raw))
                self.assertEqual(extract_pdf(blob), raw)

    def test_bad_pdf_header_or_internal_filename_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '文件头'):
            pack_pdf(b'not a PDF', 'document-1.pdf')
        for name in ('../original.pdf', '原件.pdf', 'file.txt', 'C:\\original.pdf'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                pack_pdf(self.raw, name)

    def test_saved_workbook_has_linked_object_shapes_and_complete_original(self):
        self.workbook()
        result = PDF.embed_pdfs(self.xlsx, [self.document()])
        self.assertEqual(result[0]['sheet'], '发票')
        self.assertEqual(result[0]['rows'], [1, 3, 5])
        self.assertEqual(result[0]['sha256'], sha256(self.raw).hexdigest())
        with zipfile.ZipFile(self.xlsx) as archive:
            self.assertEqual(extract_pdf(archive.read(result[0]['part'])), self.raw)
            self.assertEqual(len(archive.namelist()), len(set(archive.namelist())))
            sheets = [ET.fromstring(archive.read(key)) for key in archive.namelist()
                      if key.startswith('xl/worksheets/') and key.endswith('.xml')]
            objects = [node for sheet in sheets for node in sheet.iter(f'{{{PDF.S}}}oleObject')]
            # 现代与旧版路径指向同一份原件，不是两份费用或两个附件。
            self.assertEqual(len(objects), 2)
            self.assertEqual({node.get('progId') for node in objects}, {'Package'})
            self.assertEqual({node.get('dvAspect') for node in objects}, {'DVASPECT_ICON'})
            shape_id = objects[0].get('shapeId')
            prop = objects[0].find(f'{{{PDF.S}}}objectPr')
            self.assertIsNotNone(prop.find(f'{{{PDF.S}}}anchor'))
            drawing = ET.fromstring(archive.read('xl/drawings/expensePdfDrawing1.xml'))
            self.assertEqual(drawing.find(f'.//{{{PDF.D}}}cNvPr').get('id'), shape_id)
            compat = drawing.find(f'.//{{{PDF.A14}}}compatExt')
            self.assertEqual(compat.get('spid'), '_x0000_s' + shape_id)
            vml = ET.fromstring(archive.read('xl/drawings/expensePdfVml1.vml'))
            self.assertEqual(vml.find(f'{{{PDF.V}}}shape').get('id'), '_x0000_s' + shape_id)
            self.assert_all_relationships_exist(archive)
        with pdfplumber.open(BytesIO(extract_pdf(pack_pdf(self.raw, 'check.pdf')))) as original:
            self.assertEqual(len(original.pages), 3)
            self.assertIn('Original PDF - page 3', original.pages[2].extract_text())
        book = load_workbook(self.xlsx)
        self.assertEqual(book['发票']['B2'].value, '发票 & 行程「原件」.pdf')
        self.assertEqual(book['发票']['D2'].value, '1、3、5')
        self.assertTrue(book['发票']['B2'].alignment.wrap_text)
        self.assertEqual(book['发票']['B2'].alignment.vertical, 'center')
        self.assertEqual(book['发票']['A1'].fill.fgColor.rgb, 'FF305496')
        self.assertEqual(book['报销明细']['A2'].value, 100)
        book.close()

    def assert_all_relationships_exist(self, archive):
        keys = set(archive.namelist())
        for key in keys:
            if not key.endswith('.rels'):
                continue
            base = key.rsplit('/_rels/', 1)[0] if '/_rels/' in key else ''
            relations = ET.fromstring(archive.read(key))
            self.assertEqual(len(relations), len({r.get('Id') for r in relations}))
            for relation in relations:
                if relation.get('TargetMode') == 'External':
                    continue
                target = relation.get('Target')
                resolved = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(base, target))
                self.assertIn(resolved, keys, (key, target))

    def test_standard_screenshots_and_wps_cellimages_remain_byte_identical(self):
        self.workbook(screenshot=True)
        image = BytesIO()
        Image.new('RGB', (12, 20), 'red').save(image, format='JPEG')
        inject_cellimages(str(self.xlsx), [('ID_test', image.getvalue())])
        with zipfile.ZipFile(self.xlsx) as archive:
            before = {key: archive.read(key) for key in archive.namelist()
                      if key.startswith(('xl/media/', 'xl/cellimages', 'xl/_rels/cellimages',
                                         'xl/drawings/', 'xl/worksheets/sheet1'))}
        PDF.embed_pdfs(self.xlsx, [self.document()])
        with zipfile.ZipFile(self.xlsx) as archive:
            for key, payload in before.items():
                self.assertEqual(archive.read(key), payload, key)
            self.assert_all_relationships_exist(archive)

    def test_populated_template_sheet_is_preserved_and_new_material_groups_are_added(self):
        self.workbook(occupied=True)
        result = PDF.embed_pdfs(self.xlsx, [self.document(), self.document(2, role='行程单', group='行程单')])
        self.assertEqual([r['sheet'] for r in result], ['发票原件', '行程单'])
        book = load_workbook(self.xlsx)
        self.assertEqual(book['发票']['A1'].value, '自定义模版内容不能覆盖')
        self.assertEqual(book['行程单']['C2'].value, '行程单')
        book.close()
        with zipfile.ZipFile(self.xlsx) as archive:
            self.assert_all_relationships_exist(archive)

    def test_missing_or_invalid_original_keeps_previous_workbook_unchanged(self):
        self.workbook()
        before = self.xlsx.read_bytes()
        missing = self.document(path=self.root / 'missing.pdf')
        with self.assertRaisesRegex(ValueError, '缺失'):
            PDF.embed_pdfs(self.xlsx, [self.document(), missing])
        self.assertEqual(self.xlsx.read_bytes(), before)
        self.original.write_bytes(b'wrong file')
        with self.assertRaisesRegex(ValueError, '无法嵌入'):
            PDF.embed_pdfs(self.xlsx, [self.document()])
        self.assertEqual(self.xlsx.read_bytes(), before)

    def test_atomic_rewrite_cleans_temporary_files_if_final_replace_fails(self):
        self.workbook()
        before = self.xlsx.read_bytes()
        with patch.object(PDF.os, 'replace', side_effect=OSError('write failed')):
            with self.assertRaisesRegex(OSError, 'write failed'):
                PDF.embed_pdfs(self.xlsx, [self.document()])
        self.assertEqual(self.xlsx.read_bytes(), before)
        self.assertEqual(list(self.root.glob('.pdf-objects-*')), [])

    def test_no_pdfs_leaves_workbook_unchanged(self):
        self.workbook()
        before = self.xlsx.read_bytes()
        self.assertEqual(PDF.embed_pdfs(self.xlsx, []), [])
        self.assertEqual(self.xlsx.read_bytes(), before)

    def test_long_expense_row_lists_are_displayed_as_readable_ranges(self):
        self.workbook()
        PDF.embed_pdfs(self.xlsx, [self.document(rows=tuple(range(1,25))+(30,32,33))])
        book=load_workbook(self.xlsx)
        self.assertEqual(book['发票']['D2'].value,'1–24、30、32–33')
        book.close()
