"""可被独立 PDF 解析器读取的矢量测试原件，不依赖 Office 或渲染库。"""


def pdf_bytes(pages=2, label='Original PDF'):
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>', b'']
    page_ids = []
    for index in range(pages):
        page_id = len(objects) + 1
        page_ids.append(page_id)
        content = f'BT /F1 14 Tf 40 760 Td ({label} - page {index + 1}) Tj ET'.encode('ascii')
        objects += [f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> /Contents {page_id + 1} 0 R >>'.encode(),
                    f'<< /Length {len(content)} >>\nstream\n'.encode() + content + b'\nendstream']
    objects[1] = f'<< /Type /Pages /Count {pages} /Kids [{" ".join(f"{i} 0 R" for i in page_ids)}] >>'.encode()
    data = bytearray(b'%PDF-1.7\n%\xe2\xe3\xcf\xd3\n')
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f'{number} 0 obj\n'.encode() + obj + b'\nendobj\n')
    xref = len(data)
    data.extend(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]:
        data.extend(f'{offset:010} 00000 n \n'.encode())
    data.extend(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    return bytes(data)
