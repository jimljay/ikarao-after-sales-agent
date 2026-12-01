"""Quoted-history rendering never deletes the original message or inline answers."""
import unittest
from html.parser import HTMLParser
from pathlib import Path

from app.mail_display import split_quoted_content, with_display_fields


class TestMailDisplay(unittest.TestCase):
    def test_multilingual_headers_and_crlf_round_trip_without_loss(self):
        headers=[
            'On Tue, Dec 1, 2026 Alex <alex@example.com> wrote:',
            'On Tue, Dec 1, 2026\n Alex <alex@example.com> wrote:',
            'Am 1. Dezember 2026 schrieb Alex <alex@example.com>:',
            'Le 1 décembre 2026, Alex a écrit :',
            'El 1 de diciembre de 2026, Alex escribió:',
            'Alex <alex@example.com> 于2026年12月1日 周二 10:00写道：',
            '-----Original Message-----',
            'From: alex@example.com\nSent: Tuesday, December 1, 2026',
        ]
        for header in headers:
            for newline in ('\n','\r\n'):
                with self.subTest(header=header,newline=repr(newline)):
                    text=('This is the new reply.\n\n'+header+'\n> Older message\n> Even older message').replace('\n',newline)
                    body,quoted=split_quoted_content(text)
                    self.assertEqual(body,'This is the new reply.')
                    self.assertIn('Older message',quoted)
                    self.assertEqual(body+quoted,text)

    def test_inline_answers_and_quoted_only_messages_stay_visible(self):
        inline='Hello, here are my answers.\n> Does the mic charge?\nNo, it does not.\n> What color is the light?\nRed.'
        self.assertEqual(split_quoted_content(inline),(inline,''))
        quoted='> This is an entirely quoted email.\n> Please read it.'
        self.assertEqual(split_quoted_content(quoted),(quoted,''))

    def test_trailing_quote_block_can_be_folded_but_long_new_reply_is_not_cut(self):
        prefix='Long substantive customer question. '*400
        text=prefix+'\n\n> Previous reply\n> Older reply'
        body,quote=split_quoted_content(text)
        self.assertGreater(len(body),4000)
        self.assertEqual(body+quote,text)
        self.assertEqual(split_quoted_content(prefix),(prefix,''))

    def test_display_preserves_original_and_only_deduplicates_identical_message_id(self):
        text='New reply\n\nOn Tuesday, Alex wrote:\n> Previous reply'
        view={'body':text,'turns':[{'id':'m1','body':text},{'id':'m1','body':text},{'id':'m2','body':text}]}
        result=with_display_fields(view)
        self.assertEqual(result['body'],text)
        self.assertEqual(result['reply_body'],'New reply')
        self.assertEqual([t['id'] for t in result['turns']],['m1','m2'])
        self.assertEqual(result['turns'][0]['display_body'],'New reply')
        self.assertEqual(result['turns'][0]['body'],text)
        self.assertEqual(len(view['turns']),3)

    def test_confirmation_controls_are_outside_scrollable_preview(self):
        class Parse(HTMLParser):
            def __init__(self):super().__init__();self.stack=[];self.parents={};self.details=None
            def handle_starttag(self,tag,attrs):
                attrs=dict(attrs)
                if attrs.get('id'):self.parents[attrs['id']]=list(self.stack)
                if attrs.get('class')=='modal-details':self.details=list(self.stack)
                if tag not in {'input','meta','link','br','hr','img','path','rect','circle'}:self.stack.append((tag,attrs.get('class',''),attrs.get('id','')))
            def handle_endtag(self,tag):
                for i in range(len(self.stack)-1,-1,-1):
                    if self.stack[i][0]==tag:self.stack=self.stack[:i];break
        parsed=Parse();parsed.feed((Path(__file__).parents[1]/'app/static/workbench.html').read_text())
        for key in ('approved','final-send'):
            parents=parsed.parents[key]
            self.assertTrue(any(t[0]=='footer' and t[1]=='modal-footer' for t in parents))
            self.assertFalse(any(t[1]=='modal-details' for t in parents))
            self.assertTrue(any(t[2]=='confirmation' for t in parents))
