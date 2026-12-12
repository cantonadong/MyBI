"""CentBrowser smoke test on disposable pytest storage."""
import threading
import time
from pathlib import Path
import socket
import uvicorn
from playwright.sync_api import expect, sync_playwright
from test_assignment import experiment, client, app, post


def check_pagination(page, search, previous, following):
    page.get_by_role('searchbox', name=search).fill('paging-fixture')
    rows = page.locator('.exp-list-table tbody .report-actions')
    expect(rows).to_have_count(10)
    assert rows.evaluate_all("""items => {
        const positions = items.map(row => Array.from(row.querySelectorAll('button'), button => {
            const box = button.getBoundingClientRect();
            return [Math.round(box.x), Math.round(box.width)];
        }));
        return positions[0].length > 0 && positions.every(row =>
            row.every((box, index) => box[1] > 0 && box[1] === positions[0][0][1] &&
                Math.abs(box[0] - positions[0][index][0]) <= 1));
    }""")
    page.get_by_role('button', name=following, exact=True).click()
    expect(rows).to_have_count(1)
    page.get_by_role('button', name=previous, exact=True).click()
    expect(rows).to_have_count(10)

def test_browser(experiment):
    item, path, _ = experiment
    post(path+'/run')
    for _ in range(100):
        if not client.get(path).json()['running']:
            break
        time.sleep(.1)
    assert client.get(path).json()['result']
    artifacts = Path('../artifacts/mylab-smoke')
    artifacts.mkdir(parents=True, exist_ok=True)
    sock = socket.socket()
    sock.bind(('127.0.0.1',0))
    server = uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off'))
    thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
    thread.start()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path='D:/Program/CentBrowser/chrome.exe', headless=True)
            page = browser.new_page(locale='zh-CN',viewport={'width':1366,'height':800})
            page.set_default_timeout(4500)
            errors = []
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.on('response',lambda r: errors.append(str(r.status)+' '+r.url) if r.status>=400 else None)
            url = 'http://127.0.0.1:'+str(sock.getsockname()[1])
            page.goto(url, wait_until='networkidle')
            def shot(name):
                page.wait_for_timeout(200)
                page.screenshot(path=str(artifacts/(name+'.png')))
            def click(label):
                page.get_by_role('button',name=label,exact=True).first.click()
            def lab(label):
                page.get_by_role('button', name='MyLab', exact=True).hover()
                menu = page.locator('.rail-flyout')
                menu.get_by_role('link', name=label, exact=True).click()
                assert not menu.is_visible()
            lab('实验')
            page.locator('.exp-list-table tbody .report-name').first.wait_for()
            shot('home')
            assert page.locator('.exp-list-table tbody td').evaluate_all('(cells) => cells.every(c => c.scrollWidth <= c.clientWidth + 1)')

            click('Checkout V2')
            shot('detail')
            for mode in ('snapshot', 'live'):
                click('发布结果')
                dialog = page.get_by_role('dialog', name='发布结果')
                dialog.locator('input').fill('Checkout V2 ' + mode)
                dialog.locator('select').select_option(mode)
                dialog.locator('.modal-actions .primary').click()
                with page.expect_popup() as popup:
                    dialog.get_by_role('link', name='查看报表').click()
                report = popup.value
                report.on('pageerror', lambda e: errors.append(str(e)))
                report.locator('.exp-tile-head').nth(2).wait_for()
                assert report.locator('.exp-tile-head').count() == 3
                assert not report.locator('.exp-tile-empty').count()
                report.close()
                dialog.get_by_role('button', name='关闭', exact=True).click()
            assert page.locator('.exp-scorecard td').evaluate_all('(cells) => cells.length > 0 && cells.every(c => c.scrollWidth <= c.clientWidth + 1)')

            for label in ['健康检查','设计','历史结果','日志','趋势','切片','结果']:
                page.locator('.exp-tabs button').filter(has_text=label).first.click()
                page.wait_for_timeout(180)
            click('存为模板')
            page.wait_for_timeout(350)
            lab('模板库')
            shot('template')
            click('用此模板新建')
            shot('editor')
            page.get_by_label('名称',exact=True).first.fill('Checkout copy')
            page.get_by_label('标签',exact=True).first.fill('UX, onboarding')
            click('保存')
            page.get_by_role('heading',name='Checkout copy',exact=True).wait_for()
            click('开始实验')
            page.locator('dialog[open]').get_by_role('button',name='取消',exact=True).click()
            assert page.get_by_role('button',name='开始实验',exact=True).is_visible()

            for label in ['洞察','指标库','数据来源','权限','分流']:
                lab(label)
                page.wait_for_timeout(200)
            shot('allocation')
            page.locator('input[placeholder*="country"]').fill('{"country":"AU"}')
            page.get_by_label('单元 ID',exact=True).fill('0')
            click('查询')
            page.locator('output').filter(has_text='checkout').wait_for()
            page.reload(wait_until='networkidle')
            assert page.url.endswith('/experiments/allocation')
            page.set_viewport_size({'width':1024,'height':720})
            shot('compact')
            for i in range(11):
                post('/api/experiments', name=f'Paging {i}', key=f'paging-fixture-{i}',
                     variants=[{'key': 'a', 'weight': 0.5, 'is_control': True}, {'key': 'b', 'weight': 0.5}])
            page.goto(url+'/experiments',wait_until='networkidle')
            check_pagination(page, '搜索实验', '上一页', '下一页')
            shot('compact-list')
            click('样本量计算')
            shot('power')
            english=browser.new_page(locale='en-US',viewport={'width':1280,'height':720})
            english.on('pageerror',lambda e:errors.append(str(e)))
            english.goto(url+'/experiments',wait_until='networkidle')
            check_pagination(english, 'Search experiments', 'Previous', 'Next')
            english.screenshot(path=str(artifacts/'english-list.png'))
            english.goto(url+'/experiments/allocation',wait_until='networkidle')
            english.get_by_text('Save allocation',exact=True).wait_for()
            english.screenshot(path=str(artifacts/'english.png'))
            assert not errors, errors
            browser.close()
    finally:
        server.should_exit=True
        thread.join(timeout=5)
