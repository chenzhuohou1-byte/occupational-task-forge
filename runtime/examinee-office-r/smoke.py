#!/usr/bin/env python3
"""Offline runtime checks with synthetic fixtures only; no task/model measurements."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, '/opt/ale-officepy')
import openpyxl
import docx
import lxml
import uno


def run(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError(f'{command[0]} exited {result.returncode}: {result.stderr[-1200:]}')
    return result.stdout.strip()


def main():
    with tempfile.TemporaryDirectory(prefix='office-r-smoke-') as directory:
        root = Path(directory)
        rds = root / 'model.rds'
        script = root / 'probe.R'
        # Small noise avoids the documented zero-residual nls convergence trap.
        script.write_text('''library(qcc); library(MASS); library(survival)
x <- 1:6; y <- 3*exp(.15*x) + c(-1,2,-2,1,0,-1)*1e-4
fit <- nls(y ~ a*exp(b*x), start=list(a=2,b=.1), control=nls.control(maxiter=200))
stopifnot(max(abs(coef(fit)-c(a=3,b=.15))) < .01)
control <- qcc(matrix(1:20,ncol=4), type="xbar", plot=FALSE)
life <- survfit(Surv(c(1,2,3,4),c(1,0,1,1))~1)
stopifnot(all(capabilities(c("png","cairo"))))
saveRDS(list(fit=fit,control=control,life=life), commandArgs(TRUE)[1])
stopifnot(is.list(readRDS(commandArgs(TRUE)[1])))
cat(R.version.string,"qcc",as.character(packageVersion("qcc")),"survival",as.character(packageVersion("survival")))
''')
        r_version = run(['Rscript', '--vanilla', str(script), str(rds)])
        workbook = openpyxl.Workbook(); workbook.active['A1'] = 'smoke'
        workbook.save(root / 'probe.xlsx')
        assert openpyxl.load_workbook(root / 'probe.xlsx').active['A1'].value == 'smoke'
        document = docx.Document(); document.add_paragraph('smoke'); document.save(root / 'probe.docx')
        assert docx.Document(root / 'probe.docx').paragraphs[0].text == 'smoke'
        ods = root / 'probe.ods'; output = root / 'converted'; output.mkdir()
        content = '''<?xml version="1.0"?><office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:of="urn:oasis:names:tc:opendocument:xmlns:of:1.2" office:version="1.2"><office:body><office:spreadsheet><table:table table:name="Sheet1"><table:table-row><table:table-cell office:value-type="float" office:value="0" table:formula="of:=1+2"><text:p>0</text:p></table:table-cell></table:table-row></table:table></office:spreadsheet></office:body></office:document-content>'''
        manifest = '''<?xml version="1.0"?><manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2"><manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.spreadsheet"/><manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/></manifest:manifest>'''
        with zipfile.ZipFile(ods, 'w') as archive:
            archive.writestr('mimetype', 'application/vnd.oasis.opendocument.spreadsheet', compress_type=zipfile.ZIP_STORED)
            archive.writestr('content.xml', content)
            archive.writestr('META-INF/manifest.xml', manifest)
        run(['libreoffice', f'-env:UserInstallation=file://{root}/profile', '--headless',
             '--convert-to', 'ods:calc8', '--outdir', str(output), str(ods)])
        with zipfile.ZipFile(output / 'probe.ods') as archive:
            xml = ET.fromstring(archive.read('content.xml'))
        table_ns = 'urn:oasis:names:tc:opendocument:xmlns:table:1.0'
        office_ns = 'urn:oasis:names:tc:opendocument:xmlns:office:1.0'
        cell = xml.find('.//{' + table_ns + '}table-cell')
        assert cell.get('{' + table_ns + '}formula') and float(cell.get('{' + office_ns + '}value')) == 3
        print(json.dumps({'ok': True, 'R': r_version, 'Calc': run(['libreoffice', '--version']),
                          'openpyxl': openpyxl.__version__, 'docx': docx.__version__,
                          'lxml': lxml.__version__, 'formulaPreservedAndRecalculated': True}))


if __name__ == '__main__':
    main()
