"""Build on Pages from the checked-out sources and the matching public release.

The installer supplies the release tag, URLs, path checks and digest verification.
Only the reading sources, page references and file inventory are needed locally.
"""
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

install = runpy.run_path('scripts/install-release.py')
tag = install['DEFAULT_TAG']
web = Path('apps/web')
out = web / 'out'
public = web / 'public'
media_kinds = {'audio-web', 'audio-original', 'story-images', 'textbook-pages'}


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')), encoding='utf8')


def release(cache):
    download = install['download_file']
    download(install['RELEASE_ROOT'] + '/' + tag + '/manifest.json', cache / 'manifest.json')
    manifest = json.loads((cache / 'manifest.json').read_text())
    if manifest['tag'] != tag or manifest['schema_version'] != 2:
        raise ValueError('Unsupported or mismatched release manifest')
    assets = {install['safe_name'](a['name']): a for a in manifest['assets']
              if a['kind'] in media_kinds or a['name'] in ('data.zip', 'data-source.zip')}
    urls = {key: install['asset_base'](manifest, tag, a) + '/' + key for key, a in assets.items()}
    inv = manifest['file_inventory']
    inventory = cache / install['safe_name'](inv['name'])
    download(install['resource_base'](manifest, tag) + '/' + inv['name'], inventory, inv)
    for name in ('data-source.zip', 'data.zip'):
        download(urls[name], cache / name, assets[name])
    install['extract'](cache / 'data-source.zip', Path('data'))
    return inventory, assets, urls


def media_index(inventory, assets):
    # scripts/package-release.py writes uncompressed media in inventory order,
    # using force_zip64. Check the entire layout again before accepting offsets.
    local, central, counts = Counter(), Counter(), Counter()
    media = {}
    with inventory.open(encoding='utf8') as lines:
        for line in lines:
            item = json.loads(line)
            name = item['archive']
            if name not in assets or assets[name]['kind'] not in media_kinds:
                continue
            member, size = item['path'], item['bytes']
            if not re.fullmatch(r'[\w./-]+', member) or '..' in member or member.startswith('/'):
                raise ValueError('Unsafe asset path: ' + member)
            directory = assets[name]['destinations']['static']
            url = '/' + member if directory == '.' else '/' + directory + '/' + member
            if url in media or size > 8 * 1024 * 1024:
                raise ValueError('Unexpected media entry: ' + url)
            length = len(member.encode())
            start = local[name] + 30 + length + 20  # header, name and ZIP64 size fields
            media[url] = [name, start, size, item['sha256']]
            local[name] = start + size
            central[name] += 46 + length
            counts[name] += 1
    for name, a in assets.items():
        if a['kind'] in media_kinds:
            if counts[name] != a['files'] or local[name] + central[name] + 22 != a['bytes']:
                raise ValueError('Unsupported ZIP layout: ' + name)
    print('Verified release index:', len(media), 'files in', len(counts), 'archives', flush=True)
    return media


def course_data(cache, media):
    # Use the release for its textbook page references. Course content and
    # questions still come from the current checkout via build-data.ts.
    pages = {}
    with zipfile.ZipFile(cache / 'data.zip') as archive:
        for item in archive.namelist():
            if item.endswith('/passages.json'):
                doc = json.loads(archive.read(item))
                pages[doc['bookId']] = {
                    p['id']: {'pdfPage': p['pdfPage'], 'pages': [
                        int(Path(url).stem[1:]) for url in p['pageImages']]}
                    for p in doc['passages']}
    index = cache / 'media.json'
    dump(index, {'pages': pages,
                 'images': [url for url in media if url.startswith('/story-images/')],
                 'audio': [url[7:] for url in media if url.startswith('/audio/') and url.endswith('.opus')]})
    subprocess.run(['node_modules/.bin/tsx', 'apps/web/scripts/build-data.ts'], check=True,
                   env={**os.environ, 'STUDY_MEDIA_INDEX': str(index.resolve())})
    subprocess.run([sys.executable, 'scripts/checks/content-retention.py', '--public', str(public)], check=True)

    # Resolve prebuilt MP3s and edition-specific voices without transcoding.
    voices = json.loads(Path('release/audio-version-map.json').read_text())
    pattern = re.compile(r'"/(?:audio|textbook-pages|story-images)/[^"]+"')
    used = set()
    for file in (public / 'data').rglob('*.json'):
        book = file.relative_to(public / 'data').parts
        scoped = voices.get('book_mapping', {}).get(book[1], {}) if len(book) > 1 else {}

        def resolve(match):
            url = match.group()[1:-1]
            if url.endswith('.opus'):
                url = url[:-5] + '.mp3'
            for mapping in (voices['mapping'], scoped):
                alias = mapping.get(url)
                if alias:
                    url = alias['url']
                    if media[url][3] != alias['sha256']:
                        raise ValueError('Voice digest mismatch: ' + url)
            if url not in media:
                raise ValueError('Missing media: ' + url)
            used.add(url)
            return json.dumps(url)

        text = file.read_text(encoding='utf8')
        updated = pattern.sub(resolve, text)
        if updated != text:
            file.write_text(updated, encoding='utf8')
    print('Referenced media:', len(used), flush=True)


def pack(media, urls):
    # Keep each static lookup table small. The worker uses the same shard key.
    lookup = out / 'release-index'
    lookup.mkdir(exist_ok=True)
    tables = defaultdict(dict)
    for url, value in media.items():
        if url.startswith('/audio/'):
            key = str(int(url.split('/')[3][:3], 16) % 2048)
        else:
            key = url.split('/')[1]
        tables[key][url] = value
    for key, table in tables.items():
        dump(lookup / (key + '.json'), table)
    # The exported lesson HTML and RSC files are already static. Group the
    # additional JSON fetched by review and jump mode into one file per book.
    routes = ['/audio/*', '/story-images/*', '/textbook-pages/*']
    for folder in sorted((out / 'data/books').glob('*/lessons')):
        lessons = {f.name: f.read_text(encoding='utf8') for f in folder.glob('*.json')}
        if not lessons or len(lessons) != len(list(folder.iterdir())):
            raise ValueError('Unknown lesson files: ' + str(folder))
        dump(folder.with_suffix('.json'), lessons)
        routes.append('/data/books/' + folder.parent.name + '/lessons/*')
        shutil.rmtree(folder)
    if len(routes) > 100:
        routes = routes[:3] + ['/data/books/*']
    dump(out / '_routes.json', {'version': 1, 'include': routes, 'exclude': []})
    source = Path('cloudflare/worker.js').read_text(encoding='utf8')
    (out / '_worker.js').write_text('const archives = ' + json.dumps(urls) + ';\n' + source)
    shutil.copyfile('LICENSE', out / 'LICENSE.txt')
    files = [file for file in out.rglob('*') if file.is_file()]
    largest = max(file.stat().st_size for file in files)
    if largest > 25 * 1024 * 1024 or len(files) > 20000:
        raise ValueError('Pages file limit exceeded')
    print(f'Pages: {len(files)} files, {len(routes)} routes, largest file {largest} bytes')


def build(cache):
    inventory, assets, urls = release(cache)
    media = media_index(inventory, assets)
    course_data(cache, media)
    subprocess.run(['../../node_modules/.bin/next', 'build'], cwd=web, check=True)
    pack(media, urls)


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as staging:
        build(Path(staging))
