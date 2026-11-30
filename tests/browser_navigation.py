"""Unread markers and conversation sorting, with simulated API and no radio traffic."""
from pathlib import Path
from conversation_navigation import choose_conversation
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

STATIC = Path(__file__).resolve().parents[1] / 'static'
ALICE, ZOE = 'ab' * 32, 'cd' * 32
state = dict(status='connected', host='test', port=5000, events=[], info={}, device={}, stats={},
             channels=[dict(index=0, name='#Zulu'), dict(index=1, name='#Alpha')],
             contacts={ZOE: dict(type=1, adv_name='Zoe'), ALICE: dict(type=1, adv_name='Alice')},
             conversations=[])
messages = []
preferences = dict(revision=0, read={}, opened={})

with sync_playwright() as p:
    browser = p.chromium.launch(executable_path='/usr/bin/chromium', headless=True)
    page = browser.new_page(viewport=dict(width=1280, height=900))
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))

    def route(r):
        url = urlparse(r.request.url)
        if url.path == '/api/messages':
            query = parse_qs(url.query)
            r.fulfill(json=[m for m in messages if m['kind'] == query['kind'][0]
                            and m['target'] == query['target'][0][:12]])
        elif url.path == '/api/terminal-settings':
            if r.request.method == 'POST':
                changes = r.request.post_data_json
                legacy = changes.get('legacy', {})
                for name in ('theme', 'sort'):
                    if name in legacy:
                        preferences.setdefault(name, legacy[name])
                    if name in changes:
                        preferences[name] = changes[name]
                for source in (legacy, changes):
                    for name in ('read', 'opened'):
                        preferences[name].update(source.get(name, {}))
                preferences['revision'] += 1
            r.fulfill(json=preferences)
        elif url.path.startswith('/api/'):
            r.fulfill(json=state)
        else:
            r.fulfill(path=STATIC / (url.path.lstrip('/') or 'index.html'))

    stream_stub = '''window.EventSource=class {
      constructor(){this.listeners={};window.testStream=this;queueMicrotask(()=>this.listeners.open?.());}
      addEventListener(name,callback){this.listeners[name]=callback;}
    };'''
    page.route('**/*', route)
    page.add_init_script(stream_stub)

    def refresh():
        page.evaluate('(data)=>testStream.listeners.state({data:JSON.stringify(data)})', state)

    def message(kind, target, direction='in'):
        mid = len(messages) + 1
        messages.append(dict(id=mid, kind=kind, target=target, direction=direction,
                             text=f'Message {mid}', timestamp=100+mid, status='received'))
        existing = next((c for c in state['conversations'] if c['kind'] == kind and c['target'] == target), None)
        if existing is None:
            existing = dict(kind=kind, target=target, incoming_id=0)
            state['conversations'].append(existing)
        existing.update(latest_id=mid, last_activity=100+mid)
        if direction == 'in':
            existing['incoming_id'] = mid
        page.evaluate('(data)=>testStream.listeners.message({data:JSON.stringify(data)})',
                      dict(conversations=state['conversations']))

    page.goto('http://mesh.test/')
    page.evaluate("""() => {
        localStorage.setItem('meshcore-theme','light');
        localStorage.setItem('meshcore-navigation-v1','{"sort":"abc"}');
    }""")
    page.reload()
    refresh()
    expect(page.locator('html')).to_have_attribute('data-theme', 'light')
    page.wait_for_function("localStorage.getItem('meshcore-theme')===null")
    expect(page.locator('#conversation-kind option')).to_have_text(['Channels', 'Direktnachrichten', 'Roomserver'])
    expect(page.locator('#channels')).to_be_visible()
    expect(page.locator('#contacts')).to_be_hidden()
    expect(page.locator('#rooms')).to_be_hidden()
    expect(page.locator('#channels button')).to_have_text(['#Alpha', '#Zulu'])
    expect(page.locator('#contacts button')).to_have_text(['Alice', 'Zoe'])
    message('channel', '0')
    message('dm', ZOE[:12])
    message('dm', ALICE[:12], 'out')
    expect(page.locator('#channels button[data-unread]')).to_have_count(1)
    expect(page.locator('#contacts button[data-unread]')).to_have_count(1)
    expect(page.locator('#channels button[data-unread] .unread-dot')).to_have_count(1)
    expect(page.locator('#contacts button[data-unread] .unread-dot')).to_have_count(1)
    assert page.locator('#channels .unread-dot').evaluate('(e)=>getComputedStyle(e).backgroundColor') == 'rgb(239, 68, 68)'
    page.locator('#conversation-sort').select_option('recent')
    expect(page.locator('#channels button')).to_have_text(['#Zulu', '#Alpha'])
    expect(page.locator('#contacts button')).to_have_text(['Alice', 'Zoe'])
    choose_conversation(page, 'contacts', target=ZOE)
    expect(page.locator('#messages')).to_contain_text('Message 2')
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    expect(page.locator('#contacts button')).to_have_text(['Zoe', 'Alice'])
    message('dm', ZOE[:12])
    expect(page.locator('#messages')).to_contain_text('Message 4')
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    page.evaluate("Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'})")
    message('dm', ZOE[:12])
    expect(page.locator('#messages')).to_contain_text('Message 5')
    expect(page.locator('#contacts button[data-unread]')).to_have_count(1)
    page.evaluate("delete document.visibilityState; document.dispatchEvent(new Event('visibilitychange'))")
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    page.locator('#device-nav').click()
    page.locator('#companion-settings-nav').click()
    page.locator('#theme-select').select_option('dark-blue')
    page.wait_for_function("""async () => {
        const saved=await (await fetch('/api/terminal-settings')).json();
        return saved.theme==='dark-blue' && Math.max(...Object.values(saved.read))===5;
    }""")
    other = browser.new_page()
    other.route('**/*', route)
    other.add_init_script(stream_stub)
    other.goto('http://mesh.test/')
    other.evaluate('(data)=>testStream.listeners.state({data:JSON.stringify(data)})', state)
    expect(other.locator('html')).to_have_attribute('data-theme', 'dark-blue')
    expect(other.locator('#conversation-sort')).to_have_value('recent')
    expect(other.locator('#contacts button')).to_have_text(['Zoe', 'Alice'])
    expect(other.locator('#channels button[data-unread]')).to_have_count(1)
    expect(other.locator('#contacts button[data-unread]')).to_have_count(0)
    with page.expect_response(lambda response: response.url.endswith('/api/terminal-settings') and
                              response.request.method == 'POST') as updated:
        page.locator('#theme-select').select_option('light')
    other.evaluate('(revision)=>testStream.listeners["terminal-settings"]({data:JSON.stringify({revision})})',
                   updated.value.json()['revision'])
    expect(other.locator('html')).to_have_attribute('data-theme', 'light')
    other.close()
    page.reload()
    refresh()
    expect(page.locator('#conversation-sort')).to_have_value('recent')
    expect(page.locator('#channels button[data-unread]')).to_have_count(1)
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    message('dm', ZOE[:12])
    expect(page.locator('#contacts button[data-unread]')).to_have_count(1)
    page.locator('#conversation-sort').select_option('abc')
    expect(page.locator('#contacts button')).to_have_text(['Alice', 'Zoe'])
    page.set_viewport_size(dict(width=390, height=844))
    expect(page.locator('#conversation-sort')).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    # Task boundaries, preserved drafts, unread while observing, keyboard tabs.
    page.locator('#terminal-nav').click()
    choose_conversation(page, 'contacts', target=ZOE)
    page.locator('#message-text').fill('Entwurf bleibt')
    page.locator('#monitor-nav').click()
    message('dm', ZOE[:12])
    expect(page.locator('#contacts button[data-unread]')).to_have_count(1)
    expect(page.locator('#terminal')).to_be_hidden()
    expect(page.locator('#monitor input, #monitor form')).to_have_count(0)
    page.locator('#terminal-nav').click()
    expect(page.locator('#message-text')).to_have_value('Entwurf bleibt')
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    for width in [1440, 390]:
        page.set_viewport_size(dict(width=width, height=900))
        for tab in ['terminal', 'monitor', 'device', 'mesh']:
            page.locator(f'#{tab}-nav').click()
            expect(page.locator('main > [role=tabpanel]:visible')).to_have_count(1)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (tab, width)
            page.screenshot(path=f'/tmp/mesh-{tab}-{width}.png', full_page=True)
    page.locator('#device-nav').click()
    for width in [1440, 390]:
        page.set_viewport_size(dict(width=width, height=900))
        for tab in ['device-cli', 'channel-manager', 'contact-manager', 'device-companion', 'companion-settings']:
            page.locator(f'#{tab}-nav').click()
            expect(page.locator('#device > [role=tabpanel]:visible')).to_have_count(1)
            expect(page.locator(f'#{tab}')).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (tab, width)
    page.locator('#channel-manager-nav').click()
    page.locator('#new-channel-name').fill('#entwurf')
    page.locator('#channel-manager-nav').press('ArrowRight')
    expect(page.locator('#contact-manager-nav')).to_be_focused()
    page.locator('#contact-manager-nav').press('End')
    expect(page.locator('#companion-settings')).to_be_visible()
    page.locator('#companion-settings-nav').press('ArrowRight')
    expect(page.locator('#device-cli-nav')).to_be_focused()
    page.locator('#device-cli-nav').press('ArrowLeft')
    expect(page.locator('#companion-settings-nav')).to_be_focused()
    page.locator('#companion-settings-nav').press('Home')
    expect(page.locator('#device-cli')).to_be_visible()
    page.locator('#channel-manager-nav').click()
    page.locator('#terminal-nav').click()
    page.locator('#device-nav').click()
    expect(page.locator('#new-channel-name')).to_have_value('#entwurf')
    expect(page.locator('#new-channel-name')).to_be_visible()
    page.locator('#terminal-nav').focus()
    page.keyboard.press('ArrowRight')
    expect(page.locator('#monitor-nav')).to_be_focused()
    expect(page.locator('#monitor')).to_be_visible()
    page.locator('#pause').click()
    event = dict(type='RX_LOG_DATA', time=100, payload=dict(payload_type=4, adv_name='Test relay'))
    page.evaluate('(e)=>testStream.listeners.radio({data:JSON.stringify(e)})', event)
    expect(page.locator('#events tr')).to_have_count(0)
    page.locator('#event-filter').select_option('4')
    expect(page.locator('#events tr')).to_have_count(0)
    page.locator('#pause').click()
    expect(page.locator('#events tr')).to_have_count(1)
    expect(page.locator('#events')).to_contain_text('Test relay')
    # Long names wrap fully in every category, including unbroken identifiers.
    long_name = 'Sehr langer vollständiger Gesprächsname ' + 'X' * 90
    state['channels'][1]['name'] = long_name
    state['contacts'][ALICE]['adv_name'] = long_name
    state['contacts']['ef' * 32] = dict(type=3, adv_name=long_name)
    refresh()
    page.locator('#terminal-nav').click()
    for width in [1440, 320]:
        page.set_viewport_size(dict(width=width, height=844))
        if page.locator('#conversation-back').is_visible():
            page.locator('#conversation-back').click()
        for kind, group in [('channel', 'channels'), ('dm', 'contacts'), ('room', 'rooms')]:
            page.locator('#conversation-kind').select_option(kind)
            expect(page.locator('.conversation-items:visible')).to_have_count(1)
            button = page.locator(f'#{group} button').filter(has_text=long_name)
            expect(button).to_have_text(long_name)
            assert button.evaluate("""el => {
                const style=getComputedStyle(el);
                return style.whiteSpace==='normal' && style.overflowWrap==='anywhere'
                    && el.scrollWidth<=el.clientWidth && el.scrollHeight<=el.clientHeight
                    && el.clientHeight>parseFloat(style.lineHeight)*2;
            }"""), (kind, width)
            page.screenshot(path=f'/tmp/mesh-conversations-{kind}-{width}.png')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    # Large lists must keep the terminal and composer within the viewport.
    state['channels'] += [dict(index=i, name=f'#Channel {i}') for i in range(2, 42)]
    state['contacts'].update({f'{i:064x}': dict(type=1, adv_name=f'Kontakt {i}') for i in range(80)})
    state['contacts'].update({f'{i:064x}': dict(type=3, adv_name=f'Room {i}') for i in range(80, 100)})
    refresh()
    page.locator('#terminal-nav').click()
    if page.locator('#conversation-back').is_visible():page.locator('#conversation-back').click()
    choose_conversation(page, 'contacts', name='Zoe')
    for width, height in [(1440, 900), (1024, 600), (800, 500), (390, 844)]:
        page.set_viewport_size(dict(width=width, height=height))
        page.evaluate('window.scrollTo(0,0)')
        layout = page.evaluate('''()=>{
          const composer=document.querySelector('#composer').getBoundingClientRect();
          const terminal=document.querySelector('#terminal').getBoundingClientRect();
          return {bottom:composer.bottom, terminalBottom:terminal.bottom,
                  pageHeight:document.documentElement.scrollHeight, viewport:innerHeight};
        }''')
        assert abs(layout['terminalBottom'] - layout['bottom']) <= 13, (width, layout)
        assert layout['pageHeight'] <= max(layout['viewport'], layout['bottom'] + 13), (width, layout)
        if width > 700:
            assert layout['pageHeight'] <= height + 1, (width, layout)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
    page.locator('#conversation-back').click()
    message('dm', ZOE[:12])
    expect(page.locator('#contacts button[data-unread]')).to_have_count(1)
    expect(page.locator('.terminal-content')).to_be_hidden()
    page.locator('#conversation-return').click()
    expect(page.locator('#contacts button[data-unread]')).to_have_count(0)
    expect(page.locator('#message-text')).to_have_value('Entwurf bleibt')
    assert not errors, errors
    browser.close()
print('Unread and sorting checks passed (desktop/mobile, simulated API).')
