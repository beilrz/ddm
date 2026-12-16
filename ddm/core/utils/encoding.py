import codecs
import re


# A character outside the Basic Multilingual Plane (e.g., an emoji) whose two
# UTF-16 surrogates were encoded separately instead of as one 4-byte sequence.
_SURROGATE_PAIR = re.compile('[\ud800-\udbff][\udc00-\udfff]')
_SURROGATE = re.compile('[\ud800-\udfff]')
_HIGH_SURROGATE_AT_END = re.compile('[\ud800-\udbff]$')

REPLACEMENT_CHARACTER = '�'


def _replace_invalid_bytes(error):
    """
    Codec error handler that decodes separately encoded surrogates like
    'surrogatepass' and replaces all other invalid bytes like 'replace'.
    """
    try:
        return codecs.lookup_error('surrogatepass')(error)
    except UnicodeError:
        return codecs.replace_errors(error)


codecs.register_error('ddm_surrogatepass_or_replace', _replace_invalid_bytes)


def _join_surrogate_pair(match):
    high, low = match.group()
    return chr(0x10000 + ((ord(high) - 0xD800) << 10) + (ord(low) - 0xDC00))


class Utf8Repairer:
    """
    Incrementally decodes UTF-8 data and repairs invalid sequences instead of
    failing on them.

    Background: Some clients encode a character outside the Basic Multilingual
    Plane (e.g., an emoji) as two separately encoded UTF-16 surrogates. This
    happens when JSZip (used by the uploader application) encodes a string and
    one of its internal chunk boundaries falls between the two surrogates. The
    result is not valid UTF-8, but the character can be restored without loss.

    - Separately encoded surrogate pairs are joined to the character they
      represent (lossless).
    - Any other invalid bytes and surrogates without a partner are replaced
      with U+FFFD, in which case the attribute 'lossy' is set to True. If
      replace_invalid is False, other invalid bytes raise a UnicodeDecodeError
      instead.

    The attribute 'repaired' is True as soon as anything had to be repaired.
    """

    def __init__(self, replace_invalid=True):
        self.replace_invalid = replace_invalid
        self.repaired = False
        self.lossy = False
        self._decoder = codecs.getincrementaldecoder('utf-8')('surrogatepass')
        self._replacing = False
        self._held_back = ''

    def decode(self, data, final=False):
        """
        Decodes the next chunk of data and returns the repaired text. A high
        surrogate at the end of the chunk is held back until the next call, as
        its partner may be at the beginning of the next chunk.
        """
        state = self._decoder.getstate()
        try:
            text = self._decoder.decode(data, final)
        except UnicodeDecodeError:
            if self._replacing or not self.replace_invalid:
                raise
            # Decode this and all following chunks with replacement of
            # invalid bytes.
            self._decoder = codecs.getincrementaldecoder('utf-8')(
                'ddm_surrogatepass_or_replace')
            self._decoder.setstate(state)
            self._replacing = True
            self.repaired = self.lossy = True
            text = self._decoder.decode(data, final)

        text = self._held_back + text
        self._held_back = ''
        if not _SURROGATE.search(text):
            return text

        self.repaired = True
        if not final:
            match = _HIGH_SURROGATE_AT_END.search(text)
            if match:
                self._held_back = match.group()
                text = text[:-1]

        text = _SURROGATE_PAIR.sub(_join_surrogate_pair, text)
        text, n_unpaired = _SURROGATE.subn(REPLACEMENT_CHARACTER, text)
        if n_unpaired:
            self.lossy = True
        return text


def decode_utf8_with_repair(data, replace_invalid=True):
    """
    Decodes UTF-8 encoded bytes and repairs invalid sequences (see
    Utf8Repairer).

    Returns:
        tuple: The decoded text and a boolean indicating whether invalid data
            had to be replaced (i.e., whether the repair was lossy).
    """
    repairer = Utf8Repairer(replace_invalid=replace_invalid)
    text = repairer.decode(data, final=True)
    return text, repairer.lossy


def repair_utf8_chunks(chunks, repairer=None):
    """
    Yields UTF-8 encoded chunks of data with invalid sequences repaired (see
    Utf8Repairer). Chunk boundaries may fall within a character.

    Args:
        chunks: An iterable of bytes-like objects.
        repairer (Utf8Repairer): Optional; can be passed to check afterwards
            whether anything had to be repaired.
    """
    if repairer is None:
        repairer = Utf8Repairer()
    for chunk in chunks:
        text = repairer.decode(chunk)
        if text:
            yield text.encode('utf-8')
    text = repairer.decode(b'', final=True)
    if text:
        yield text.encode('utf-8')
