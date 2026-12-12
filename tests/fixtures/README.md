# OLE Package 互操作参考

`poi-5.4.1-native.hex` 是 Apache POI 5.4.1 `Ole10Native.writeOut` 的原始输出，
不是本项目封装器生成的预期值。PDF 内容为 `pdf_fixture.pdf_bytes(pages=2)`，
label 为 `document-7.pdf`，filename 与 command 均为 `C:\Embedded\document-7.pdf`。

该参考覆盖 NUL 结尾字符串、两个 WORD 标记、含 NUL 的 DWORD 路径长度、
DWORD 原件长度、原件内容及末尾两个零字节。回归逐字节比较此参考，
避免写入器和自写提取器使用同一种错误格式而相互验证通过。

来源与字段定义：
[Apache POI Ole10Native 源码](https://github.com/apache/poi/blob/REL_5_4_1/poi/src/main/java/org/apache/poi/poifs/filesystem/Ole10Native.java)。

生成参考时使用 Apache POI 的公开 API：

```java
Ole10Native record = new Ole10Native("document-7.pdf",
    "C:\\Embedded\\document-7.pdf", "C:\\Embedded\\document-7.pdf", originalPdf);
record.writeOut(outputStream);
```

同时用 `Ole10Native.createFromEmbeddedOleObject` 验证实际 CFB 文件：
旧对象复现原件长度被误读为 1,163,672,131，修正对象成功提取原始 884 字节 PDF。
这属于独立格式互操作校验，不能代替客户端实测。用户另于 2026-12-12 确认修正后的测试表在 Windows 可打开 PDF。
