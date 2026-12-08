"""Closing-column row guides preserve scans and expose blank rows to Vision."""
from io import BytesIO
from base64 import b64decode
from pathlib import Path
import json
import unittest
from unittest.mock import patch
from PIL import Image
import test_pdf_trial_balance as existing
from src.ingest import pdf_trial_balance as pdf


class ReadingAidTests(unittest.TestCase):
    def test_row_rules_separate_labels_and_closing_cells_without_hiding_ink(self):
        image=Image.new('L',(200,100),255)
        image.putpixel((150,25),0);image.putpixel((150,65),0);image.putpixel((199,46),0)
        before=image.tobytes()
        tsv=('block_num\tpar_num\tline_num\tleft\ttop\twidth\theight\ttext\n'
             '1\t1\t1\t10\t20\t50\t10\tFirst\n'
             '1\t1\t1\t140\t22\t30\t10\t10.00\n'
             '1\t1\t2\t10\t60\t50\t10\tSecond\n'
             '1\t1\t2\t140\t62\t30\t10\t20.00\n')
        with patch.object(pdf.shutil,'which',return_value='ocr'),patch.object(pdf.subprocess,'run') as ocr:
            ocr.return_value.stdout=tsv.encode()
            result=pdf._row_reading_view(image)
        self.assertEqual(image.tobytes(),before)
        self.assertEqual(result.size,image.size)
        self.assertEqual(result.getpixel((150,25)),0)
        self.assertEqual(result.getpixel((150,65)),0)
        self.assertEqual(result.getpixel((199,46)),0)
        self.assertTrue(any(result.getpixel((100,y))<255 for y in range(33,60)))

    def test_missing_ocr_retains_original_scan(self):
        image=Image.new('L',(100,100),210)
        with patch.object(pdf.shutil,'which',return_value=None):
            self.assertEqual(pdf._row_reading_view(image).tobytes(),image.tobytes())

    def test_live_page_images_include_the_reading_aid(self):
        calls=[]
        def guide(image):
            calls.append(image.size);view=image.copy();view.putpixel((0,0),0);return view
        with patch.dict('os.environ',{'AI_PROVIDER':'live'}),patch.object(pdf,'_row_reading_view',side_effect=guide):
            images=pdf._render_page_images(Path('tests/fixtures/multipage_trial_balance.pdf'),2)
        self.assertEqual(len(calls),2)
        for part in images:
            with Image.open(BytesIO(b64decode(part['image_url']['url'].split(',',1)[1]))) as image:
                self.assertEqual(image.getpixel((0,0)),0)

    def test_live_wrong_column_and_shifted_row_replays_remain_rejected(self):
        for case,layout in [('picard_angst_pvt_ltd','signed_closing'),('svt_partnership','closing_pair')]:
            payloads=json.loads((Path('tests/fixtures/backtest')/case/'vision_miss_closure.json').read_text())
            # No visual guide or alternative model may weaken exact rejection.
            with self.subTest(case=case),self.assertRaisesRegex(pdf._VisionDiscrepancy,'do not reconcile'):
                replies=iter(payloads)
                with patch.object(pdf,'call_ai',side_effect=lambda messages,replies=replies,**kw: kw['validate_response'](json.dumps(next(replies)))), \
                     patch.object(pdf,'_extract_pages',return_value=['']),patch.object(pdf,'_render_page_images',return_value=[]):
                    existing.PdfTrialBalanceTests().read(scanned_tally_layout=layout)

    def test_provider_view_trims_only_the_ocr_bounded_outer_margin(self):
        sizes=[]
        def guide(image):
            view=image.copy();sizes.append(view.size)
            view.info['reading_box']=(10,10,view.width-10,view.height-10)
            view.putpixel((10,10),0)
            return view
        with patch.dict('os.environ',{'AI_PROVIDER':'live'}),patch.object(pdf,'_row_reading_view',side_effect=guide,create=True):
            images=pdf._render_page_images(Path('tests/fixtures/multipage_trial_balance.pdf'),2,reading_view=True)
        for part,(width,height) in zip(images,sizes,strict=True):
            with Image.open(BytesIO(b64decode(part['image_url']['url'].split(',',1)[1]))) as image:
                self.assertEqual(image.size,(width-20,height-20))
                self.assertEqual(image.getpixel((0,0)),0)
