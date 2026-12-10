"""Browser upload API and real orchestrator preparation, without Google calls."""
import io
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
import pytest
from PIL import Image
from agent.db import production, schema
from agent.services import production_assets as assets, production_references as refs
from tests.unit.test_production import database, client, payload
from tests.unit.test_production_orchestrator import setup


def picture(fmt='PNG', color='orange'):
    stream=io.BytesIO();Image.new('RGB',(32,24),color).save(stream,format=fmt);return stream.getvalue()


@pytest.fixture(autouse=True)
def output_root(tmp_path,monkeypatch):
    monkeypatch.setattr(assets,'OUTPUT_DIR',tmp_path/'outputs')


async def draft(client):
    return (await client.post('/api/production/jobs',json=payload())).json()


@pytest.mark.parametrize('count',[1,3])
async def test_upload_multiple_preview_and_idempotent_retry(client,count):
    job=await draft(client)
    files=[('files',(f'photo{n}.png',picture(color=['orange','blue','green'][n]),'text/plain')) for n in range(count)]
    response=await client.post(f'/api/production/jobs/{job["id"]}/references',files=files)
    assert response.status_code==201,response.text
    saved=response.json();assert saved['status']=='DRAFT' and len(saved['references'])==count
    for ref in saved['references']:
        assert ref['job_id']==job['id'] and ref['flow_media_id'] is None
        assert Path(ref['local_path']).is_relative_to(assets.job_dir(job['id']))
        preview=await client.get(ref['file_url'])
        assert preview.status_code==200 and preview.headers['content-type']=='image/png'
        Image.open(io.BytesIO(preview.content)).verify()
    retry=await client.post(f'/api/production/jobs/{job["id"]}/references',files=files)
    assert len(retry.json()['references'])==count


@pytest.mark.parametrize('name,data',[('x.svg',b'<svg/>'),('x.png',b''),('x.png',b'not a picture'),('x.bmp',picture('BMP'))])
async def test_invalid_images_rejected_atomically(client,name,data):
    job=await draft(client)
    response=await client.post(f'/api/production/jobs/{job["id"]}/references',files=[('files',('good.png',picture(),'image/png')),('files',(name,data,'image/png'))])
    assert response.status_code==422
    assert (await production.get_job(job['id']))['references']==[]


@pytest.mark.parametrize('name,fmt',[('IMG_2478.PNG','JPEG'),('renamed.jpg','PNG'),('photo.webp','WEBP'),('UPPER.PNG','PNG')])
async def test_valid_content_is_accepted_regardless_of_filename_extension(client,name,fmt):
    """Smoke-test regression: JPEG bytes named .PNG were rejected by extension/content agreement."""
    job=await draft(client)
    response=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':(name,picture(fmt),'application/octet-stream')})
    assert response.status_code==201,response.text
    ref=response.json()['references'][0]
    assert ref['metadata']['content_type']=={'JPEG':'image/jpeg','PNG':'image/png','WEBP':'image/webp'}[fmt]
    preview=await client.get(ref['file_url'])
    assert preview.status_code==200 and Image.open(io.BytesIO(preview.content)).format==fmt


async def test_path_traversal_filename_is_only_display_name(client):
    job=await draft(client)
    r=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('../../outside.png',picture(),'image/png')})
    assert r.status_code==201
    ref=r.json()['references'][0]
    assert ref['metadata']['filename']=='outside.png'
    assert Path(ref['local_path']).name!='outside.png'
    assert Path(ref['local_path']).is_relative_to(assets.job_dir(job['id']))


async def test_draft_delete_ownership_and_running_protection(client,database):
    job=await draft(client);other=await draft(client)
    r=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('photo.png',picture(),'image/png')})
    ref=r.json()['references'][0];url=f'/api/production/jobs/{job["id"]}/references/{ref["id"]}'
    assert (await client.delete(f'/api/production/jobs/{other["id"]}/references/{ref["id"]}')).status_code==404
    for status in ['PREPARING','COMPLETED']:
        await database.execute('UPDATE production_job SET status=? WHERE id=?',(status,job['id']));await database.commit()
        assert (await client.delete(url)).status_code==409
        assert (await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('x.png',picture(),'image/png')})).status_code==409
    await database.execute("UPDATE production_job SET status='DRAFT' WHERE id=?",(job['id'],));await database.commit()
    assert (await client.delete(url)).json()['references']==[]
    assert (await client.get(ref['file_url'])).status_code==404


async def test_limits_and_unknown_job(client,monkeypatch):
    job=await draft(client);monkeypatch.setattr(refs,'MAX_IMAGE_BYTES',5)
    r=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('x.png',picture(),'image/png')})
    assert r.status_code==422
    assert (await client.post(f'/api/production/jobs/{uuid4()}/references',files={'files':('x.png',picture(),'image/png')})).status_code==404
    monkeypatch.setattr(refs,'MAX_BODY_BYTES',5)
    assert (await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('x.png',picture(),'image/png')})).status_code==413


async def test_run_uploads_browser_reference_once_and_persists(setup):
    client,flow,runner=setup;job=await draft(client)
    r=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('new.png',picture(),'image/png')})
    assert r.status_code==201
    await client.post(f'/api/production/jobs/{job["id"]}/run')
    await runner.tick();await runner.tick();await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['references'][0]['flow_media_id'] and saved['references'][0]['status']=='COMPLETED'
    assert len(flow.uploads)==1 and flow.uploads[0]['project_id']==job['flowkit_project_id']
    assert saved['status']=='GENERATING_IMAGE'
    await schema.close_db();await schema.init_db();await runner.tick()
    assert len(flow.uploads)==1


async def test_captcha_preserves_file_and_resumes_same_attempt(setup,monkeypatch):
    client,flow,runner=setup;job=await draft(client)
    response=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('new.png',picture(),'image/png')})
    path=Path(response.json()['references'][0]['local_path']);original=flow.upload_image
    monkeypatch.setattr(flow,'upload_image',AsyncMock(return_value={'error':'CAPTCHA_FAILED: grecaptcha not available'}))
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='WAITING_CONNECTION' and path.is_file() and not saved['generated_image']
    flow.connected=False;await runner.tick()
    monkeypatch.setattr(flow,'upload_image',original);flow.connected=True
    await runner.tick();await runner.tick()
    saved=await production.get_job(job['id'])
    assert len(flow.uploads)==1 and saved['references'][0]['flow_media_id']
    assert len([a for a in saved['attempts'] if a['stage']=='PREPARING'])==1

@pytest.mark.parametrize('fmt,extension',[('JPEG','jpg'),('WEBP','webp')])
async def test_supported_formats(client,fmt,extension):
    job=await draft(client)
    response=await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':(f'new.{extension}',picture(fmt),'application/octet-stream')})
    assert response.status_code==201
    asset=response.json()['references'][0]
    assert (await client.get(asset['file_url'])).status_code==200


async def test_generated_image_preview_is_cached_and_refreshed(client,monkeypatch):
    from agent.models.production import ProductionAssetCreate
    from agent.services.flow_client import get_flow_client
    job=await draft(client)
    asset=await production.create_asset(job['id'],ProductionAssetCreate(kind='GENERATED_IMAGE',status='COMPLETED',flow_media_id=uuid4(),remote_url='https://expired.test/image'))
    calls=[]
    async def download(url,path):
        calls.append(url)
        if 'expired' in url:raise ValueError('expired')
        path.write_bytes(picture())
    flow=AsyncMock();flow.connected=True;flow.get_media.return_value={'data':{'image':{'fifeUrl':'https://fresh.test/image'}}}
    monkeypatch.setattr(assets,'_download_video',download)
    monkeypatch.setattr('agent.services.flow_client.get_flow_client',lambda:flow)
    url=f'/api/production/assets/{asset["id"]}/file'
    first=await client.get(url)
    assert first.status_code==200 and first.headers['content-type']=='image/png'
    second=await client.get(url)
    assert second.content==first.content and len(calls)==2
    flow.get_media.assert_awaited_once_with(asset['flow_media_id'])


async def test_empty_form_and_nonfile_path_input_rejected(client):
    job=await draft(client);url=f'/api/production/jobs/{job["id"]}/references'
    assert (await client.post(url,json={'local_path':'C:/secret.png'})).status_code in (400,422)
    assert (await client.post(url,data={'files':'C:/secret.png'})).status_code in (400,422)
    assert (await production.get_job(job['id']))['references']==[]

async def test_webp_upload_ignores_windows_mime_registry(setup,monkeypatch):
    import mimetypes
    monkeypatch.setattr(mimetypes,'guess_type',lambda *_:(None,None))
    client,flow,runner=setup;job=await draft(client)
    await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('new.webp',picture('WEBP'),'image/webp')})
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick();await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='GENERATING_IMAGE'
    assert len(flow.uploads)==1 and flow.uploads[0]['mime_type']=='image/webp'


async def test_local_read_failure_can_retry_same_job_via_run_without_erasing_history(setup,monkeypatch):
    import agent.services.production_orchestrator as coordinator
    client,flow,runner=setup;job=await draft(client)
    await client.post(f'/api/production/jobs/{job["id"]}/references',files={'files':('new.webp',picture('WEBP'),'image/webp')})
    original=coordinator._read_reference
    def fail(_):raise ValueError('Missing Windows MIME')
    monkeypatch.setattr(coordinator,'_read_reference',fail)
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick()
    failed=await production.get_job(job['id'])
    assert failed['can_retry_reference'] and not flow.uploads and not flow.images
    monkeypatch.setattr(coordinator,'_read_reference',original)
    await client.post(f'/api/production/jobs/{job["id"]}/run');await runner.tick();await runner.tick()
    saved=await production.get_job(job['id'])
    assert saved['status']=='GENERATING_IMAGE' and len(flow.uploads)==1
    assert [a['status'] for a in saved['attempts'] if a['stage']=='PREPARING']==['FAILED','COMPLETED']
    assert not saved['can_retry_reference']
