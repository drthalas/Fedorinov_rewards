from io import BytesIO
import sqlite3
import time
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from PIL import Image, ImageOps
from pypdf import PdfReader
from backend.app.main import app
from backend.app.repositories.summary import normalized_summary_filters
from backend.app.services.summary_booklets import SummaryBookletError
from backend.app.services.summary_pdf import generate_summary_matrix_pdf
from backend.app.services.summary_pdf_jobs import SummaryPDFJobs
from tests import test_ale474_summary_booklets as fixture


class SummaryPDFJobTests(unittest.TestCase):
    _create_db = fixture.SummaryBookletsTests._create_db
    tearDown = fixture.SummaryBookletsTests.tearDown
    wait = fixture.SummaryBookletsTests.wait
    wait_state = fixture.SummaryBookletsTests.wait_state

    def setUp(self):
        fixture.SummaryBookletsTests.setUp(self)
        self.jobs = SummaryPDFJobs()
        with sqlite3.connect(self.db_path) as db:
            db.execute("create table guide_lev_4(id integer primary key,idl integer,name text)")

    def test_zero_one_multiple_and_output_parity(self):
        with self.assertRaises(SummaryBookletError):
            self.jobs.prepare(self.settings, normalized_summary_filters(name_id='999'))
        for filters in [normalized_summary_filters(name_id='3'), normalized_summary_filters()]:
            for orientation in ['portrait', 'landscape']:
                job = self.jobs.prepare(self.settings, filters, 'main_foto,front_foto,book1_foto', 'true', 'reward_number', orientation)
                state = self.wait(job)
                self.assertEqual((state['state'], state['completed'], state['total'], state['percent']),
                                 ('ready', 1 if filters.name_id else 5, 1 if filters.name_id else 5, 100))
                baseline = generate_summary_matrix_pdf(self.settings, filters, 'main_foto,front_foto,book1_foto', 'true', 'reward_number', orientation)
                left = PdfReader(BytesIO(self.jobs.content(self.settings, job['id'])))
                right = PdfReader(BytesIO(baseline.content))
                self.assertEqual(len(left.pages), len(right.pages))
                for a,b in zip(left.pages,right.pages):
                    self.assertEqual(a.mediabox,b.mediabox)
                    self.assertEqual(a.extract_text(),b.extract_text())
                    self.assertEqual(a.get_contents().get_data(),b.get_contents().get_data())
                    self.assertEqual(len(a.images),len(b.images))

    def test_export_extracts_full_size_photos_with_original_detail(self):
        folder = self.root / "Source" / "1"
        original = folder / "award.jpg"
        rotated = folder / "document.jpg"
        transparent = folder / "transparent.png"
        small = folder / "small.png"
        Image.effect_mandelbrot((2401, 1603), (-2.5, -1.5, 1, 1.5), 30).convert("RGB").save(original)
        exif = Image.Exif()
        exif[274] = 6
        Image.linear_gradient("L").resize((811, 579)).save(rotated, exif=exif)
        Image.new("RGBA", (630, 801), (91, 82, 73, 128)).save(transparent)
        Image.new("RGB", (13, 9), (29, 21, 12)).save(small)
        before = {path: path.read_bytes() for path in (original, rotated, transparent, small)}

        with sqlite3.connect(self.db_path) as db:
            db.execute("update rewards set front_foto='Source/1/award.jpg' where id=10")
            db.execute("update rewards set front_foto='Source/1/document.jpg' where id=14")
            db.execute("update person set main_foto='Source/1/transparent.png', card1_foto='Source/1/small.png' where id=1")

        for orientation in ("portrait", "landscape"):
            job = self.jobs.prepare(self.settings, normalized_summary_filters(name_id="1"),
                                    "front_foto,main_foto,card1_foto", pdf_orientation=orientation)
            self.assertEqual(self.wait(job)["state"], "ready")
            pdf = PdfReader(BytesIO(self.jobs.content(self.settings, job["id"])))
            extracted = {picture.image.size: picture for page in pdf.pages for picture in page.images}
            jpeg = extracted[(2401, 1603)].indirect_reference.get_object()
            self.assertIn("/DCTDecode", jpeg["/Filter"])
            self.assertEqual(jpeg.get_data(), before[original])
            for path, size in [(rotated, (579, 811)), (transparent, (630, 801)), (small, (13, 9))]:
                with self.subTest(orientation=orientation, source=path.name), Image.open(path) as source:
                    expected = ImageOps.exif_transpose(source)
                    output = extracted[size].image.convert(expected.mode)
                    self.assertEqual(output.tobytes(), expected.tobytes())

        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_real_pause_play_stop_cleanup_double_start_restart(self):
        with sqlite3.connect(self.db_path) as db:
            for i in range(10,400):
                db.execute('insert into person(id,fio) values (?,?)',(i,f'Тест {i:04d}'))
        filters = normalized_summary_filters()
        job = self.jobs.prepare(self.settings, filters)
        self.jobs.control(self.settings, job['id'], 'pause')
        paused = self.wait_state(job, {'paused'})
        time.sleep(.3)
        frozen = self.jobs.status(self.settings, job['id'])
        self.assertEqual((frozen['completed'],frozen['total'],frozen['percent']),
                         (paused['completed'],paused['total'],paused['percent']))
        self.assertEqual(self.jobs.prepare(self.settings, filters)['id'],job['id'])
        self.jobs.control(self.settings,job['id'],'resume')
        self.assertEqual(self.wait_state(job,{'ready'})['percent'],100)
        job = self.jobs.prepare(self.settings,filters)
        self.jobs.control(self.settings,job['id'],'pause')
        self.wait_state(job,{'paused'})
        directory = self.jobs.jobs[job['id']].directory.name
        self.jobs.control(self.settings,job['id'],'stop')
        self.assertEqual(self.wait_state(job,{'stopped'})['state'],'stopped')
        from pathlib import Path
        self.assertFalse(Path(directory).exists())
        with self.assertRaises(SummaryBookletError):self.jobs.content(self.settings,job['id'])
        self.assertIsNone(self.jobs.active(self.settings))
        retry = self.jobs.prepare(self.settings,normalized_summary_filters(name_id='3'))
        self.assertNotEqual(retry['id'],job['id'])
        self.assertEqual(self.wait(retry)['state'],'ready')

    def test_worker_error_cleanup_retry_and_http_save_open_contract(self):
        with patch('backend.app.routers.legacy.summary_pdf_jobs', self.jobs), TestClient(app) as client:
            start = client.post('/summary/pdf-jobs',data={'name_id':'3','include_reward_number':'true'})
            self.assertEqual(start.status_code,200)
            job=start.json();self.assertEqual(self.wait(job)['state'],'ready')
            self.assertEqual(client.get('/summary/pdf-jobs/'+job['id']).json()['percent'],100)
            response=client.get('/summary/pdf-jobs/'+job['id']+'/file')
            self.assertEqual(response.status_code,200)
            self.assertTrue(response.content.startswith(b'%PDF-'))
            self.assertIn('X-Fedorinov-Open-Copy-Token',response.headers)
            self.assertEqual(client.get('/summary/pdf-jobs/unknown').status_code,404)
            self.assertEqual(client.post('/summary/pdf-jobs',data={'name_id':'999'}).status_code,400)
        payload = self.jobs.jobs[job['id']].payload.copy()
        payload['matrix'] = dict(rows=[dict(id=1,photo_paths='invalid')])
        self.jobs.snapshots['broken']=(self.jobs.database(self.settings),payload,time.monotonic())
        broken = self.jobs.start(self.settings,'broken')
        self.assertEqual(self.wait(broken)['state'],'failed')
        self.assertIsNone(self.jobs.jobs[broken['id']].directory)
        self.assertIsNone(self.jobs.active(self.settings))
        with self.assertRaises(SummaryBookletError):self.jobs.content(self.settings,broken['id'])
        retry = self.jobs.prepare(self.settings,normalized_summary_filters(name_id='3'))
        self.assertEqual(self.wait(retry)['state'],'ready')


if __name__ == '__main__':unittest.main()
