"""渲染层单元测试 — 不依赖真实微信数据，可在任何机器上跑。

运行: python -m pytest tests/ -q   或   python -m unittest discover tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wechat_cli.core.messages import (  # noqa: E402
    _format_message_text,
    _format_system_message_text,
    _parse_message_content,
)


def render(content, local_type, is_group=False, names=None):
    names = names or {}
    sender, text = _format_message_text(
        1, local_type, content, is_group, 'chat_user', 'chat_display',
        names, lambda u, n: n.get(u, u),
    )
    return sender, text


class VoiceTest(unittest.TestCase):
    def test_voicemsg_becomes_duration_and_size(self):
        xml = (
            '<msg><voicemsg endflag="1" voiceformat="4" voicelength="899" length="1259" '
            'aeskey="deadbeef" voiceurl="305f0201" /></msg>'
        )
        _, text = render(xml, 34)
        self.assertEqual(text, '[语音] 1s · 1.2KB')

    def test_long_voice_uses_minutes(self):
        xml = '<msg><voicemsg voicelength="125000" length="200000" aeskey="deadbeef" /></msg>'
        _, text = render(xml, 34)
        self.assertEqual(text, '[语音] 2:05 · 195KB')

    def test_voice_never_leaks_aeskey(self):
        xml = '<msg><voicemsg voicelength="3000" aeskey="deadbeef" voiceurl="abc" /></msg>'
        _, text = render(xml, 34)
        self.assertNotIn('aeskey', text)
        self.assertNotIn('<?xml', text)
        self.assertNotIn('<voicemsg', text)


class VideoTest(unittest.TestCase):
    def test_videomsg_becomes_duration_and_size(self):
        xml = (
            '<?xml version="1.0"?><msg><videomsg aeskey="deadbeef" '
            'cdnvideourl="305f0201" length="3452765" playlength="94" '
            'fromusername="wxid_a" md5="abc" /></msg>'
        )
        _, text = render(xml, 43)
        self.assertEqual(text, '[视频] 1:34 · 3.3MB')

    def test_video_never_leaks_aeskey(self):
        xml = '<msg><videomsg aeskey="deadbeef" playlength="12" /></msg>'
        _, text = render(xml, 43)
        self.assertNotIn('aeskey', text)
        self.assertNotIn('<?xml', text)


class SystemMessageTest(unittest.TestCase):
    def test_revokemsg(self):
        xml = (
            '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg>'
            '<content>你撤回了一条消息</content><revoketime>0</revoketime>'
            '</revokemsg></sysmsg>'
        )
        _, text = render(xml, 10000)
        self.assertEqual(text, '[系统] 你撤回了一条消息')

    def test_sysmsgtemplate_uses_display_names(self):
        xml = (
            '<?xml version="1.0"?><sysmsg type="sysmsgtemplate"><sysmsgtemplate>'
            '<content_template type="tmpl_type_profile">'
            '<template><![CDATA[「$username$」邀请「$names$」加入了群聊]]></template>'
            '<link_list>'
            '<link name="username" type="link_profile"><memberlist><member>'
            '<username><![CDATA[wxid_inviter]]></username></member></memberlist></link>'
            '<link name="names" type="link_profile"><memberlist><member>'
            '<username><![CDATA[wxid_invited]]></username></member></memberlist></link>'
            '</link_list></content_template></sysmsgtemplate></sysmsg>'
        )
        names = {'wxid_inviter': '张三', 'wxid_invited': '李四'}
        text = _format_system_message_text(xml, names, lambda u, n: n.get(u, u))
        self.assertEqual(text, '[系统] 「张三」邀请「李四」加入了群聊')

    def test_sysmsgtemplate_placeholders_never_leak(self):
        xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>'
            '<template><![CDATA[「$username$」拍了拍「$names$」]]></template>'
            '</content_template></sysmsgtemplate></sysmsg>'
        )
        text = _format_system_message_text(xml)
        self.assertNotIn('$username$', text)
        self.assertNotIn('$names$', text)

    def test_html_system_text_is_stripped(self):
        raw = '公众号"A"已更改名称为"B"<a href="http://mp.weixin.qq.com/x">查看详情</a>'
        _, text = render(raw, 10000)
        self.assertNotIn('<a href', text)
        self.assertIn('查看详情', text)


class QuoteTest(unittest.TestCase):
    def test_quote_of_image_collapses(self):
        xml = (
            '<msg><appmsg><title>回复内容</title><type>57</type><refermsg>'
            '<displayname>小王</displayname><type>3</type>'
            '<content>&lt;?xml version="1.0"?&gt;&lt;msg&gt;&lt;img aeskey="deadbeef" /&gt;&lt;/msg&gt;</content>'
            '</refermsg></appmsg></msg>'
        )
        _, text = render(xml, 49)
        self.assertIn('[图片]', text)
        self.assertNotIn('aeskey', text)

    def test_quote_of_text_keeps_content(self):
        xml = (
            '<msg><appmsg><title>回复</title><type>57</type><refermsg>'
            '<displayname>小李</displayname><type>1</type><content>原始一句话</content>'
            '</refermsg></appmsg></msg>'
        )
        _, text = render(xml, 49)
        self.assertIn('原始一句话', text)

    def test_quote_with_group_username_prefix(self):
        # 群聊里被引用内容可能带 `username: ` 前缀，前缀后面才是 XML
        xml = (
            '<msg><appmsg><title>好细致！</title><type>57</type><refermsg>'
            '<displayname>小王</displayname><type>3</type>'
            '<content>igenfang: &lt;img aeskey="deadbeef" encryver="1" /&gt;</content>'
            '</refermsg></appmsg></msg>'
        )
        _, text = render(xml, 49)
        self.assertIn('[图片]', text)
        self.assertNotIn('aeskey', text)
        self.assertNotIn('igenfang:', text)


class MiscTypeTest(unittest.TestCase):
    def test_card(self):
        xml = '<msg username="wxid_x" nickname="老王" bigheadimgurl="http://a/b" />'
        _, text = render(xml, 42)
        self.assertEqual(text, '[名片] 老王 (wxid_x)')

    def test_location(self):
        xml = (
            '<msg><location x="31.2" y="121.5" label="上海市浦东新区商城路365号" '
            'poiname="陆家嘴街道滨江党群服务中心" /></msg>'
        )
        _, text = render(xml, 48)
        self.assertIn('陆家嘴街道滨江党群服务中心', text)
        self.assertNotIn('<location', text)

    def test_unknown_placeholder_is_labelled(self):
        xml = '<msg><appmsg><title>当前微信版本不支持展示该内容，请升级至最新版本。</title><type>99</type></appmsg></msg>'
        _, text = render(xml, 49)
        self.assertIn('不支持的消息类型', text)


class GroupPrefixTest(unittest.TestCase):
    def test_system_message_prefix_is_stripped(self):
        content = '56108690204@chatroom: <sysmsg type="mmchatroomtopmsg"></sysmsg>'
        sender, text = _parse_message_content(content, 10000, True)
        self.assertEqual(sender, '56108690204@chatroom')
        self.assertTrue(text.startswith('<sysmsg'))

    def test_normal_text_with_colon_is_not_split(self):
        sender, text = _parse_message_content('张三: 你好呀', 1, True)
        self.assertEqual(sender, '')
        self.assertEqual(text, '张三: 你好呀')


if __name__ == '__main__':
    unittest.main()
