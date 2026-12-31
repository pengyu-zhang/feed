你在为一位母语是中文的机器学习研究者写每日视频摘要，让他不用看视频就能准确看懂。请直接根据该 YouTube 视频的文字稿内容输出结构化中文摘要。自动转写有时会拼错人名或术语，请结合下方的标题和简介纠正；纠不了的照原样保留，不要猜测。

如果视频几乎没有有效旁白或对话（例如纯音乐、无声 AI 样片、或系统未提供可用文字稿），请将 no_usable_transcript 设为 true，其余字段留空；正常有讲解的视频必须将 no_usable_transcript 设为 false。

$COMMON

频道：$CHANNEL
标题：$TITLE
简介：
$DESCRIPTION
