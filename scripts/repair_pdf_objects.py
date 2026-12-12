#!/usr/bin/env python3
"""修复 1d3023a 导出表的 Windows PDF 对象格式；仅另存文件，不连接数据库。"""
import argparse
from pathlib import Path
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.pipeline.pdf_objects import repair_workbook


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='旧版报销明细表或台账 .xlsx')
    parser.add_argument('output', type=Path, nargs='?', help='另存路径；默认加 .windows 后缀')
    args = parser.parse_args()
    output = args.output or args.source.with_name(args.source.stem + '.windows.xlsx')
    try:
        count = repair_workbook(args.source, output)
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        parser.exit(1, f'修复未完成：{exc}\n')
    print(f'已修复 {count} 个 PDF 对象，原表保留：{output}')


if __name__ == '__main__':
    main()
