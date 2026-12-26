from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

from docx import Document
from docx.shared import RGBColor
from pypdf import PdfWriter

from config import Settings
from doc_parser import parse_materials_to_markdown
from exporter import build_delivery_package
from lesson_review import course_roles, review, fingerprint
from output_names import status_path
from pdf_material import _render_cells


def hit(text, x=.2, y=.3):
    return {"text":text,"score":.99,"box":[x,y,.2,.02]}


class HandoutTests(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.md=self.root/"handout.md"
        self.pdf=self.root/"notes.pdf"
        w=PdfWriter()
        for _ in range(3):
            w.add_blank_page(500,700)
        w.write(self.pdf)

    def receipt(self):
        return json.loads(self.md.with_suffix(".materials.json").read_text())["files"]

    def test_ocr_after_repeated_header_with_page_numbers_and_caching(self):
        def native(page):
            return ["Language course "+str(page.page_number+1),"Footer text"],[],False
        with patch("pdf_material._native",native), patch("page_ocr.pdf_ocr",return_value=[hit("Der Tisch")]) as ocr:
            for _ in range(2):
                md=parse_materials_to_markdown([self.pdf],self.md)
            self.assertEqual(ocr.call_count,3)
            self.assertNotIn("Language course",md)
            self.assertNotIn("Footer text",md)
            self.assertEqual(md.count("Der Tisch"),3)
            self.assertEqual(self.receipt()[0]["ocr_pages"],[1,2,3])
            self.assertIn("## 第 3 页",md)

    def test_one_missing_page_blocks_publish(self):
        with patch("page_ocr.pdf_ocr",side_effect=[[hit("Beispiel")],[],[hit("Aufgabe")]]):
            with self.assertRaisesRegex(ValueError,"缺失"):
                parse_materials_to_markdown([self.pdf],self.md)
        self.assertEqual(self.receipt()[0]["missing_pages"],[2])
        self.assertFalse(self.md.exists())

    def test_ocr_failure_is_not_success(self):
        with patch("page_ocr.pdf_ocr",side_effect=RuntimeError("offline failure")):
            with self.assertRaises(ValueError):
                parse_materials_to_markdown([self.pdf],self.md)
        self.assertEqual(self.receipt()[0]["ocr"],"失败")

    def test_aligned_ocr_rows(self):
        table=_render_cells([hit(t,x,y) for x,t in ((.1,"Frage"),(.55,"Ja"),(.8,"Nein")) for y in (.2,.3,.4)])
        self.assertEqual(table.count("| Frage | Ja | Nein |"),3)

    def test_empty_word_text_and_missing_files_rejected(self):
        p=self.root/"empty.docx"
        Document().save(p)
        for path in (p,self.root/"gone.txt"):
            with self.assertRaises(ValueError):
                parse_materials_to_markdown([path],self.md)

    def test_word_table_and_style(self):
        d=Document()
        d.add_paragraph().add_run("Beispiel").font.color.rgb=RGBColor(255,0,0)
        d.add_table(rows=1,cols=2).cell(0,0).text="Wort"
        p=self.root/"red.docx"
        d.save(p)
        md=parse_materials_to_markdown([p],self.md)
        self.assertIn("#FF0000",md)
        self.assertIn("| Wort |",md)

    def test_archive_same_names_checksum_and_source_changes(self):
        p,q=self.root/"a.txt",self.root/"more"/"a.txt"
        q.parent.mkdir()
        p.write_text("Teil eins")
        q.write_text("Teil zwei")
        parse_materials_to_markdown([p,q],self.md)
        out=self.root/"out"
        def export():
            return build_delivery_package("Reading",0,self.md,p,q,{"source_docs":[str(p),str(q)]},
                                          Settings(output_dir=out),self.root/"tmp")
        md=export()
        archive=status_path(md).parent
        self.assertEqual((archive/"原件"/"a.txt").read_bytes(),p.read_bytes())
        self.assertEqual((archive/"原件"/"2"/"a.txt").read_bytes(),q.read_bytes())
        self.assertIn("SHA-256 一致",(archive/"原件清单.md").read_text())
        p.write_text("changed")
        with self.assertRaises(ValueError):
            export()
        self.assertEqual(list(out.glob("*.md")),[md])


class AttributionTests(TestCase):
    def test_swapped_and_unknown(self):
        for t,s in (("A","B"),("B","A"),("0","1")):
            turns=[(t,0,"你先看这道题"),(s,1,"我在读例句。"*120)]*5+[("C",4,"嗯")]
            labels=course_roles(turns)
            self.assertIn("老师",labels[t])
            self.assertIn("学生",labels[s])
            self.assertIn("待核实",labels["C"])
            self.assertIn("待核实",course_roles([(s,0,"老师老师老师")])[s])

    def test_uncertainty_and_exact_review(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/".course2notion").mkdir()
            path=root/".course2notion"/"校对词表.json"
            ear="[00:12] Kuchen im Zimmer"
            glossary={"rules":[{"source":"语音","raw":"Kuchen","target":"Küche","context":["Zimmer"]}]}
            path.write_text(json.dumps(glossary))
            self.assertIn("待核实",review("Küche",ear,"","course",root)[0])
            self.assertEqual(review("Küche","[00:07] Kuchen essen","Küche","course",root)[0],"[00:07] Kuchen essen")
            glossary["confirmed"]={fingerprint(ear,""):{"语音/00:12/Kuchen":"verified"}}
            path.write_text(json.dumps(glossary))
            output=review("",ear,"","course",root)[0]
            self.assertIn("[00:12] Küche im Zimmer",output)
            self.assertIn("原识别 Kuchen",output)
            self.assertNotIn("已核对",review("",ear+"!","","course",root)[0])
