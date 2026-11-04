"""Behavioral checks: python -X utf8 -m unittest discover -s scripts -p test_generate.py."""
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree

import numpy as np
from PIL import Image
import generate as cloud


class WordcloudTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def input(self, name, text):
        path = self.root/name
        path.write_text(text, encoding='utf-8')
        return path

    def read(self, path, **overrides):
        args = cloud.build_parser().parse_args(['--input', str(path), '--output', str(self.root/'cloud')])
        for key, value in overrides.items():
            setattr(args, key, value)
        return cloud.read_input(args, [])

    def test_equivalent_weighted_formats(self):
        inputs = {
            'a.json': '{"words":[{"word":"高质量发展","weight":3},{"word":"AI tools","weight":2},{"word":"高质量发展","weight":2}]}',
            'b.csv': '关键词,词频\n高质量发展,5\nAI tools,2\n',
            'c.tsv': 'word\tweight\n高质量发展\t5\nAI tools\t2\n',
            'd.txt': '高质量发展\t5\nAI tools\t2\n',
        }
        for name, source in inputs.items():
            with self.subTest(name=name):
                terms, label = self.read(self.input(name, source))
                self.assertEqual([(t.word, t.weight) for t in terms], [('高质量发展', 5), ('AI tools', 2)])
                self.assertIn('来源未声明', label)

    def test_invalid_weights_and_empty_input(self):
        for weight in [0, -1, 'nan', 'inf', True, None]:
            with self.subTest(weight=weight), self.assertRaises(ValueError):
                cloud.normalize([{'word': '创新', 'weight': weight}], [])
        with self.assertRaises(ValueError):
            cloud.normalize([], [])

    def test_english_text_counts(self):
        terms, label = self.read(self.input('article.txt', 'Quality quality and innovation. Innovation innovation!'), input_mode='text')
        self.assertEqual([(t.word, t.weight) for t in terms], [('innovation', 3), ('quality', 2)])
        self.assertIn('分词计数', label)

    def test_chinese_text_with_dictionary(self):
        try:
            import jieba
        except ImportError:
            self.skipTest('optional jieba is not installed')
        dictionary = self.input('terms.txt', '质量强国\n科技创新\n')
        source = self.input('article.txt', '质量强国依靠科技创新，科技创新推动质量强国。')
        terms, _ = self.read(source, input_mode='text', terms=str(dictionary))
        counts = {t.word: t.weight for t in terms}
        self.assertEqual(counts['质量强国'], 2)
        self.assertEqual(counts['科技创新'], 2)

    def test_render_reproducibility_transparency_and_vector(self):
        source = self.input('input.json', json.dumps({'质量': 10, '创新': 8, '标准': 6, '品牌': 4, '安全': 3, '工匠': 2}))
        outputs = []
        for name in ['one', 'two']:
            prefix = self.root/name
            cloud.main(['--input', str(source), '--output', str(prefix), '--width', '480', '--height', '480', '--scale', '1', '--transparent', '--shape', 'circle', '--vertical-ratio', '0', '--title', '<test & title>'])
            outputs.append(prefix)
        a = json.loads(Path(str(outputs[0])+'.layout.json').read_text(encoding='utf-8'))
        b = json.loads(Path(str(outputs[1])+'.layout.json').read_text(encoding='utf-8'))
        self.assertEqual(a['layout'], b['layout'])
        self.assertEqual(a['placed'], 6)
        self.assertEqual(a['quality']['overlap_pixels'], 0)
        self.assertEqual(a['quality']['outside_pixels'], 0)
        self.assertTrue(all(r['rotation'] == 0 for r in a['layout']))
        with Image.open(Path(str(outputs[0])+'.png')) as image:
            self.assertEqual(image.size, (480, 480))
            alpha = np.asarray(image.getchannel('A'))
            self.assertEqual(int(alpha[0, 0]), 0)
            self.assertEqual(int(alpha.max()), 255)
        svg = ElementTree.parse(Path(str(outputs[0])+'.svg'))
        ns = {'s': 'http://www.w3.org/2000/svg'}
        self.assertTrue(svg.findall('.//s:path', ns))
        self.assertEqual(svg.findall('.//s:text', ns), [])
        self.assertEqual(svg.find('s:title', ns).text, '<test & title>')
        html = Path(str(outputs[0])+'.html').read_text(encoding='utf-8')
        self.assertIn('data:image/png;base64,', html)
        self.assertNotIn('<test & title>', html)

    def test_omitted_terms_are_reported(self):
        source = self.input('many.json', json.dumps({f'词语{n}': 100-n for n in range(30)}))
        prefix = self.root/'crowded'
        cloud.main(['--input', str(source), '--output', str(prefix), '--width', '240', '--height', '240', '--scale', '1', '--min-font', '40', '--max-font', '50', '--max-words', '20'])
        report = json.loads(Path(str(prefix)+'.layout.json').read_text(encoding='utf-8'))
        self.assertGreater(len(report['omitted']), 10)
        self.assertEqual(report['placed']+len(report['omitted']), 30)
        self.assertTrue(report['warnings'])

    def test_mentions_recounts_duplicates_and_includes_compounds(self):
        source = self.input('body.txt', '高质量发展需要质量支撑。国家安全关系公共安全。')
        keywords = self.input('keywords.json', json.dumps({'words': [
            {'word': '质量', 'weight': 999}, {'word': '质量', 'weight': 999},
            {'word': '高质量发展', 'weight': 999}]}))
        core = self.input('core.txt', '安全\n')
        terms, label = self.read(source, input_mode='mentions', keywords=str(keywords), core_terms=str(core))
        self.assertEqual({t.word: t.weight for t in terms}, {'质量': 2, '安全': 2, '高质量发展': 1})
        self.assertIn('正文全部提及', label)
        missing = self.input('missing.txt', '不存在\n')
        with self.assertRaisesRegex(ValueError, '未在统计正文'):
            self.read(source, input_mode='mentions', keywords=str(missing))

    def test_core_survives_selection_and_containment_without_adding_counts(self):
        source = self.input('weighted.json', '{"质量":2,"高质量发展":1,"创新":10,"安全":1}')
        core = self.input('core.txt', '质量\n安全\n')
        args = cloud.apply_style(cloud.build_parser().parse_args([
            '--input', str(source), '--output', str(self.root/'result'),
            '--core-terms', str(core), '--containment', 'prefer-core', '--max-words', '2']))
        terms, _ = cloud.read_input(args, [])
        selected, omitted, report = cloud.select_terms(terms, args, [])
        self.assertEqual({t.word: t.weight for t in selected}, {'质量': 2, '安全': 1})
        self.assertEqual(report['removed_for_containment'], ['高质量发展'])
        self.assertEqual({r['word'] for r in omitted}, {'创新', '高质量发展'})
        args.max_words = 1
        with self.assertRaisesRegex(ValueError, '核心词数量'):
            cloud.select_terms(terms, args, [])
        args.max_words = 4
        args.containment = 'error'
        with self.assertRaisesRegex(ValueError, '包含关系'):
            cloud.select_terms(terms, args, [])

    def test_core_conflict_does_not_silently_drop_either_core(self):
        source = self.input('weighted.json', '{"质量":2,"高质量发展":1}')
        core = self.input('core.txt', '质量\n高质量发展\n')
        args = cloud.apply_style(cloud.build_parser().parse_args([
            '--input', str(source), '--output', str(self.root/'result'),
            '--core-terms', str(core), '--containment', 'prefer-core']))
        terms, _ = cloud.read_input(args, [])
        warnings = []
        selected, _, report = cloud.select_terms(terms, args, warnings)
        self.assertEqual(len(selected), 2)
        self.assertEqual(len(report['unresolved_pairs']), 1)
        self.assertTrue(warnings)
        args.core_terms = str(self.input('absent.txt', '能源\n'))
        with self.assertRaisesRegex(ValueError, '核心词缺少'):
            cloud.select_terms(terms, args, [])

    def test_upright_vertical_png_and_svg_share_glyph_positions(self):
        source = self.input('weighted.json', '{"质量强国":3,"科技创新":2,"人工智能":1}')
        core = self.input('core.txt', '人工智能\n')
        prefix = self.root/'stacked'
        cloud.main(['--input', str(source), '--output', str(prefix), '--width', '480', '--height', '480',
                    '--scale', '1', '--min-font', '14', '--max-font', '58',
                    '--vertical-ratio', '1', '--vertical-mode', 'stacked', '--core-terms', str(core)])
        report = json.loads(Path(str(prefix)+'.layout.json').read_text(encoding='utf-8'))
        self.assertEqual(report['placed'], 3)
        for r in report['layout']:
            self.assertEqual(r['orientation'], 'stacked')
            self.assertEqual(r['rotation'], 0)
            xy = r['glyph_positions']
            self.assertTrue(all(x == xy[0][0] for x, y in xy))
            self.assertTrue(all(b[1] > a[1] for a, b in zip(xy, xy[1:])))
        self.assertTrue(next(r['core'] for r in report['layout'] if r['word']=='人工智能'))
        svg = ElementTree.parse(Path(str(prefix)+'.svg'))
        uses = svg.findall('.//{http://www.w3.org/2000/svg}use')
        expected = [xy for r in report['layout'] for xy in r['glyph_positions']]
        self.assertEqual(len(uses), len(expected))
        for use, (x,y) in zip(uses, expected):
            self.assertIn(f'translate({x:.4f},{y:.4f})', use.attrib['transform'])
        with Image.open(Path(str(prefix)+'.png')) as png:
            self.assertGreater(len(png.getcolors(png.width*png.height)), 4)

    def test_reference_defaults_and_explicit_style_overrides(self):
        parser = cloud.build_parser()
        args = cloud.apply_style(parser.parse_args(['--input','a','--output','b']))
        self.assertEqual((args.width,args.height,args.font_style,args.vertical_mode,args.palette),
                         (1800,760,'bold','stacked','reference'))
        args = cloud.apply_style(parser.parse_args(['--input','a','--output','b','--style','ink',
                                                  '--font-style','fangsong','--width','900','--palette','ocean']))
        self.assertEqual((args.width,args.font_style,args.palette), (900,'fangsong','ocean'))
        for style in cloud.FONT_CANDIDATES:
            args.font_style = style
            path, font = cloud.load_font(args, [cloud.Term('质量安全', 1)])
            self.assertTrue(Path(path).is_file())
            font.close()

    def test_exported_core_metadata_is_inherited_and_can_be_overridden(self):
        source = self.input('saved.words.json', '{"core_terms":["安全"],"words":[{"word":"安全","weight":1},{"word":"创新","weight":10}]}')
        args = cloud.apply_style(cloud.build_parser().parse_args([
            '--input', str(source), '--output', str(self.root/'roundtrip'), '--max-words','1']))
        terms, _ = cloud.read_input(args, [])
        selected, _, _ = cloud.select_terms(terms, args, [])
        self.assertEqual([t.word for t in selected], ['安全'])
        args.core_terms = str(self.input('override.txt', '创新\n'))
        selected, _, _ = cloud.select_terms(terms, args, [])
        self.assertEqual([t.word for t in selected], ['创新'])


if __name__ == '__main__':
    unittest.main()
