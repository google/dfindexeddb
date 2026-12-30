# -*- coding: utf-8 -*-
# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Parsers for Gecko encoded JavaScript values."""
from __future__ import annotations

import dataclasses
import datetime
import io
import struct
from typing import Any, List, Optional, Tuple, Union

import snappy

from dfindexeddb import errors, utils
from dfindexeddb.indexeddb import types
from dfindexeddb.indexeddb.firefox import definitions


@dataclasses.dataclass
class Blob:
  """A parsed JavaScript Blob.

  Attributes:
    index: the blob index.
    size: the blob size.
    type: the blob MIME type.
  """

  index: int
  size: int
  type: str


@dataclasses.dataclass
class File(Blob):
  """A parsed JavaScript File.

  Attributes:
    name: the file name.
    last_modified: the last modified date (in milliseconds).
  """

  name: str = ""
  last_modified: Optional[int] = None


@dataclasses.dataclass
class URLSearchParams:
  """A parsed JavaScript URLSearchParams.

  Attributes:
    params: the parameters.
  """

  params: List[Tuple[str, str]] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class FileList:
  """A parsed JavaScript FileList.

  Attributes:
    files: the list of files.
  """

  files: List[File | Blob] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class MutableFile:
  """A parsed JavaScript MutableFile.

  Attributes:
    name: the file name.
    type: the file MIME type.
  """

  name: str
  type: str


@dataclasses.dataclass
class Directory:
  """A parsed JavaScript Directory.

  Attributes:
    path: the directory path.
  """

  path: str


@dataclasses.dataclass
class WasmModule:
  """A parsed JavaScript WasmModule.

  Attributes:
    unused1: unused value 1.
    unused2: unused value 2.
  """

  unused1: int
  unused2: int


@dataclasses.dataclass
class IDBKey(utils.FromDecoderMixin):
  """An IndexedDB Key.

  Attributes:
    offset: the offset of the key.
    type: the type of the key.
    value: the value of the key.
  """

  offset: int
  type: definitions.IndexedDBKeyType
  value: Union[bytes, datetime.datetime, float, list[Any], str, None]

  @classmethod
  def FromDecoder(
      cls, decoder: utils.StreamDecoder, base_offset: int = 0
  ) -> IDBKey:
    """Decodes an IndexedDB key from the current position of the decoder.

    Args:
      decoder: the decoder.
      base_offset: the base offset.

    Returns:
      The IndexedDB Key.
    """
    offset, key_type, data = KeyDecoder(decoder.stream).DecodeKey()
    return cls(offset=offset + base_offset, type=key_type, value=data)


class KeyDecoder(utils.StreamDecoder):
  """A helper class to decode the Gecko-encoded key value."""

  def DecodeKey(self) -> Tuple[int, definitions.IndexedDBKeyType, Any]:
    """Decodes the key.

    Returns:
      a tuple comprising the offset where the key was decoded, the key type and
          the key value.
    """
    offset, key_type_bytes = self.PeekBytes(1)
    value = self._DecodeJSValInternal(key_type_bytes[0])
    if key_type_bytes[0] >= definitions.IndexedDBKeyType.ARRAY:
      key_type = definitions.IndexedDBKeyType.ARRAY
    else:
      key_type = definitions.IndexedDBKeyType(key_type_bytes[0])
    return offset, key_type, value

  def _DecodeJSValInternal(
      self, key_type: int, type_offset: int = 0, recursion_depth: int = 0
  ) -> Any:
    """Decodes a Javascript Value.

    Args:
      key_type: the key type byte value.
      type_offset: the type_offset.
      recursion_depth: the current recursion depth.

    Returns:
      the value.

    Raises:
      ParserError: when reaching maximum recursion depth or when an known key
          type has been parsed.
    """
    if recursion_depth == definitions.MAX_RECURSION_DEPTH:
      raise errors.ParserError("Reached Maximum Recursion Depth")

    value: Any = None
    if key_type - type_offset >= definitions.IndexedDBKeyType.ARRAY:
      type_offset += definitions.IndexedDBKeyType.ARRAY
      if (
          type_offset
          == definitions.IndexedDBKeyType.ARRAY * definitions.MAX_ARRAY_COLLAPSE
      ):
        _ = self.ReadBytes(1)
        type_offset = 0
        if self.NumRemainingBytes():
          _, key_bytes = self.PeekBytes(1)
          key_type = key_bytes[0]
      value = []
      while self.NumRemainingBytes() and (key_type - type_offset) != (
          definitions.IndexedDBKeyType.TERMINATOR
      ):
        value.append(
            self._DecodeJSValInternal(
                key_type, type_offset, recursion_depth + 1
            )
        )
        type_offset = 0
        if self.NumRemainingBytes():
          _, key_bytes = self.PeekBytes(1)
          key_type = key_bytes[0]

      if self.NumRemainingBytes():
        _ = self.ReadBytes(1)  # consume terminator byte

    elif key_type - type_offset == definitions.IndexedDBKeyType.STRING:
      _, value = self._DecodeAsStringy(element_size=2)
      value = value.decode("utf-16-be", errors="surrogatepass")
    elif key_type - type_offset == definitions.IndexedDBKeyType.DATE:
      _, value = self._DecodeDate()
    elif key_type - type_offset == definitions.IndexedDBKeyType.FLOAT:
      _, value = self._DecodeFloat()
    elif key_type - type_offset == definitions.IndexedDBKeyType.BINARY:
      _, value = self._DecodeAsStringy(element_size=1)
      value = bytes(value)
    else:
      raise errors.ParserError(
          f"Unknown key type parsed: {key_type - type_offset}"
      )
    return value

  def _DecodeAsStringy(self, element_size: int = 1) -> Tuple[int, bytearray]:
    """Decodes a string or binary buffer.

    Args:
      element_size: size in bytes of each decoded element (1 for binary, 2 for
          UTF-16 string code units).

    Returns:
      A tuple of the offset and the decoded bytes (big-endian UTF-16 code units
      when element_size == 2).

    Raises:
      ParserError: if an invalid type is read.
    """
    offset, type_int = self.DecodeUint8()
    if type_int % definitions.IndexedDBKeyType.ARRAY.value not in (
        definitions.IndexedDBKeyType.STRING.value,
        definitions.IndexedDBKeyType.BINARY.value,
    ):
      raise errors.ParserError(
          "Invalid type", hex(type_int), hex(type_int % 0x50)
      )

    result = bytearray()
    while self.NumRemainingBytes():
      _, first_byte = self.DecodeUint8()
      if first_byte == definitions.IndexedDBKeyType.TERMINATOR:
        break

      if not first_byte & 0x80:
        decoded = first_byte - definitions.ONE_BYTE_ADJUST
      elif element_size == 1 or not first_byte & 0x40:
        c = first_byte << 8
        if self.NumRemainingBytes():
          _, second_byte = self.DecodeUint8()
          c |= second_byte
        decoded = (c - definitions.TWO_BYTE_ADJUST - 0x8000) & (
            0xFFFF if element_size == 2 else 0xFF
        )
      else:
        c = first_byte << (16 - definitions.THREE_BYTE_SHIFT)
        if self.NumRemainingBytes():
          _, second_byte = self.DecodeUint8()
          c |= second_byte << (8 - definitions.THREE_BYTE_SHIFT)
        if self.NumRemainingBytes():
          _, third_byte = self.DecodeUint8()
          c |= third_byte >> definitions.THREE_BYTE_SHIFT
        decoded = c & 0xFFFF

      if element_size == 2:
        result.extend(struct.pack(">H", decoded))
      else:
        result.append(decoded)

    return offset + 1, result

  def _DecodeFloat(self) -> Tuple[int, float]:
    """Decodes a float.

    Returns:
      A tuple of the offset and a (double-precision) float value.

    Raises:
      ParserError if an invalid type is read
    """
    _, type_byte = self.DecodeUint8()
    if type_byte % definitions.IndexedDBKeyType.ARRAY not in (
        definitions.IndexedDBKeyType.FLOAT,
        definitions.IndexedDBKeyType.DATE,
    ):
      raise errors.ParserError(
          "Invalid type", hex(type_byte), hex(type_byte % 0x50)
      )

    float_offset, number_bytes = self.ReadBytes(
        min(8, self.NumRemainingBytes())
    )

    # pad to 64-bits
    if len(number_bytes) != 8:
      number_bytes += b"\x00" * (8 - len(number_bytes))

    int_value = struct.unpack(">q", number_bytes)[0]

    if int_value & 0x8000000000000000:
      int_value = int_value & 0x7FFFFFFFFFFFFFFF
    else:
      int_value = -int_value
    return float_offset, struct.unpack(">d", struct.pack(">q", int_value))[0]

  def _DecodeBinary(self) -> Tuple[int, bytes]:
    """Decodes a binary value.

    Returns:
      A tuple of the offset and the bytearray.

    Raises:
      ParserError: when an invalid type byte is encountered.
    """
    _, type_byte = self.ReadBytes(1)
    if (
        type_byte[0] % definitions.IndexedDBKeyType.ARRAY
        != definitions.IndexedDBKeyType.BINARY
    ):
      raise errors.ParserError(
          f"Invalid type {type_byte[0] % definitions.IndexedDBKeyType.ARRAY}"
      )
    values = bytearray()
    offset = self.stream.tell()
    while self.NumRemainingBytes():
      _, value = self.ReadBytes(1)
      if value[0] == definitions.IndexedDBKeyType.TERMINATOR:
        break
      values.append(value[0])
    return offset, bytes(values)

  def _DecodeDate(self) -> Tuple[int, datetime.datetime]:
    """Decodes a date.

    Returns:
      A tuple of the offset and the decoded datetime.
    """
    offset, value = self._DecodeFloat()
    return offset, datetime.datetime.fromtimestamp(
        value / 1000, tz=datetime.timezone.utc
    )


class JSStructuredCloneDecoder(utils.FromDecoderMixin):
  """Decodes a serialized JavaScript value.

  Attributes:
    decoder: for decoding the buffer.
    all_objects: all the decoded objects.
  """

  def __init__(self, decoder: utils.StreamDecoder):
    """Initializes the reader.

    Args:
      buffer: the serialized bytes.
    """
    self.decoder = decoder
    self.all_objects: List[Any] = []
    self._object_stack: List[Any] = []

  def _PeekTagAndData(self) -> tuple[int, int]:
    """Peeks Tag and Data values."""
    _, pair_bytes = self.decoder.PeekBytes(8)
    pair = int.from_bytes(pair_bytes, byteorder="little", signed=False)
    tag = pair >> 32
    data = pair & 0x00000000FFFFFFFF
    return tag, data

  def _DecodeTagAndData(self) -> tuple[int, int]:
    """Decodes Tag and Data values."""
    _, pair = self.decoder.DecodeUint64()
    tag = pair >> 32
    data = pair & 0x00000000FFFFFFFF
    return tag, data

  def _DecodeString(self, data: int) -> str:
    """Decodes a String.

    Args:
      data: the data value.

    Returns:
      the decoded string.

    Raises:
      ParserError: if the serialized string length is too large.
    """
    number_chars = data & 0x7FFFFFFF
    latin1 = data & 0x80000000
    if number_chars > definitions.MAX_LENGTH:
      raise errors.ParserError("Bad serialized string length")

    if latin1:
      _, char_bytes = self.decoder.ReadBytes(number_chars)
      chars = char_bytes.decode("latin-1")
    else:
      _, char_bytes = self.decoder.ReadBytes(number_chars * 2)
      chars = char_bytes.decode("utf-16-le")

    return chars

  def _DecodeBigInt(self, data: int) -> int:
    """Decodes a BigInteger.

    Args:
      data: the data value

    Returns:
      the decoded integer.
    """
    length = data & 0x7FFFFFFF
    is_negative = data & 0x80000000
    if length == 0:
      return 0
    contents = bytearray()
    for _ in range(length):
      _, element = self.decoder.ReadBytes(8)
      contents.extend(element)
    return int.from_bytes(
        contents, byteorder="little", signed=bool(is_negative)
    )

  def _DecodeTypedArray(
      self, array_type: int, number_elements: int, is_version1: bool = False
  ) -> Any:
    """Decodes a typed array.

    Args:
      array_type: the array type.
      number_elements: the number of elements.
      is_version1: True if the typed array is of version 1 type.

    Returns:
      The typed array.
    """
    self.all_objects.append(None)
    dummy_index = len(self.all_objects) - 1

    is_auto_length = number_elements == -1
    if is_auto_length:
      number_elements = 0

    if is_version1:
      self._DecodeV1ArrayBuffer(array_type, number_elements)
      byte_offset = 0  # pylint: disable=unused-variable
    else:
      value = self._StartRead()
      _, byte_offset = self.decoder.DecodeUint64()  # pylint: disable=unused-variable

    self.all_objects[dummy_index] = value  # pylint: disable=possibly-used-before-assignment
    return value

  def _DecodeArrayBuffer(self, buffer_type: int, data: int) -> bytes:
    """Decodes an ArrayBuffer.

    Args:
      buffer_type: the data type.
      data: the data value.

    Returns:
      the array buffer.
    """
    if buffer_type == definitions.StructuredDataType.ARRAY_BUFFER_OBJECT:
      _, number_bytes = self.decoder.DecodeUint64()
    elif (
        buffer_type
        == definitions.StructuredDataType.RESIZABLE_ARRAY_BUFFER_OBJECT
    ):
      _, number_bytes = self.decoder.DecodeUint64()
      _, max_bytes = self.decoder.DecodeUint64()  # pylint: disable=unused-variable
    else:
      number_bytes = data

    _, buffer = self.decoder.ReadBytes(number_bytes)
    return buffer

  def _DecodeV1ArrayBuffer(self, array_type: int, number_elements: int) -> None:
    """Decodes a V1 ArrayBuffer.

    Not currently implemented.

    Raises:
      NotImplementedError: because it's not yet supported.
    """
    raise NotImplementedError("V1 Array Buffer not supported")

  def DecodeValue(self) -> Any:
    """Decodes a Javascript value."""
    if not self._DecodeHeader():
      return None

    tag, _ = self._PeekTagAndData()
    if tag == definitions.StructuredDataType.TRANSFER_MAP_HEADER:
      raise errors.ParserError("Transfer Map is not supported.")

    value = self._StartRead()

    while self._object_stack:
      offset = self.decoder.stream.tell() % 8
      if offset:
        self.decoder.stream.seek(8 - offset, io.SEEK_CUR)
      tag, _ = self._PeekTagAndData()
      obj = self._object_stack[-1]
      if tag == definitions.StructuredDataType.END_OF_KEYS:
        self._object_stack.pop()
        _, _ = self._DecodeTagAndData()
        continue

      expect_key_value_pairs = isinstance(obj, (dict, set))
      key = self._StartRead()
      if isinstance(key, types.Null) and expect_key_value_pairs:
        self._object_stack.pop()
        continue

      if isinstance(obj, types.JSSet):
        obj.values.add(key)
      elif isinstance(obj, types.JSArray):
        field = self._StartRead()
        obj.values[key] = field
      else:
        field = self._StartRead()
        obj[key] = field

    return value

  def _DecodeHeader(self) -> bool:
    """Decodes the header.

    Returns:
      True if the correct header tag is read.

    Raises:
      ParserError: when a header tag is not found.
    """
    tag, _ = self._DecodeTagAndData()
    if tag != definitions.StructuredDataType.HEADER:
      raise errors.ParserError("Header tag not found.")
    return True

  def _DecodeRegexp(self, flags: int) -> types.RegExp:
    """Decodes a regular expression.

    Args:
      flags: the regular expression flags.

    Raises:
      ParserError: when the string tag is not found.
    """
    tag, string_data = self._DecodeTagAndData()
    if tag != definitions.StructuredDataType.STRING:
      raise errors.ParserError("String tag not found")

    pattern = self._DecodeString(string_data)
    return types.RegExp(pattern=pattern, flags=str(flags))

  def _ReadBlobString(self) -> str:
    """Reads a length-prefixed string used in Blobs/Files.

    Returns:
      the blob string.
    """
    _, length = self.decoder.DecodeUint64()
    _, string_bytes = self.decoder.ReadBytes(length)
    return string_bytes.decode("utf-8")

  def _DecodeBlobOrFile(self, tag: int, index: int) -> Union[Blob, File]:
    """Decodes a Blob or File.

    Args:
      tag: the structured clone tag.
      index: the blob index.

    Returns:
      the decoded Blob or File.
    """
    _, size = self.decoder.DecodeUint64()
    mime_type = self._ReadBlobString()

    if tag == definitions.StructuredCloneTags.BLOB:
      return Blob(index=index, size=size, type=mime_type)

    last_modified = None
    if tag == definitions.StructuredCloneTags.FILE:
      _, last_modified = self.decoder.DecodeUint64()
    elif tag == definitions.StructuredCloneTags.FILE_WITHOUT_LASTMODIFIEDDATE:
      last_modified = 0x7FFFFFFFFFFFFFFF  # INT64_MAX

    name = self._ReadBlobString()

    return File(
        index=index,
        size=size,
        type=mime_type,
        name=name,
        last_modified=last_modified,
    )

  def _DecodeURLSearchParams(self) -> URLSearchParams:
    """Decodes URLSearchParams."""
    _, param_count = self.decoder.DecodeUint32()
    _, _ = self.decoder.DecodeUint32()
    params = []
    for _ in range(param_count):
      key = self._ReadBlobString()
      value = self._ReadBlobString()
      params.append((key, value))
    return URLSearchParams(params=params)

  def _DecodeFileList(self, data: int) -> FileList:
    """Decodes a FileList.

    Args:
      data: the number of files in the list.
    """
    files = []
    for _ in range(data):
      _, tag = self.decoder.DecodeUint32()
      _, index = self.decoder.DecodeUint32()
      if tag != definitions.StructuredCloneTags.FILE:
        raise errors.ParserError("Unexpected tag in FileList", hex(tag))

      files.append(self._DecodeBlobOrFile(tag, index))
    return FileList(files=files)

  def _DecodeStructuredCloneTypes(self, tag: int, data: int) -> Any:
    """Decodes structured clone types.

    Args:
      tag: the structured clone tag.
      data: the data.
    """
    if tag == definitions.StructuredCloneTags.URLSEARCHPARAMS:
      return self._DecodeURLSearchParams()

    if tag == definitions.StructuredCloneTags.FILELIST:
      return self._DecodeFileList(data)

    if tag in (
        definitions.StructuredCloneTags.BLOB,
        definitions.StructuredCloneTags.FILE,
        definitions.StructuredCloneTags.FILE_WITHOUT_LASTMODIFIEDDATE,
    ):
      return self._DecodeBlobOrFile(tag, data)

    if tag == definitions.StructuredCloneTags.WASM_MODULE:
      _, unused1 = self.decoder.DecodeUint32()
      _, unused2 = self.decoder.DecodeUint32()
      return WasmModule(unused1=unused1, unused2=unused2)

    if tag == definitions.StructuredCloneTags.MUTABLEFILE:
      mutable_file_type = self._ReadBlobString()
      mutable_file_name = self._ReadBlobString()
      return MutableFile(name=mutable_file_name, type=mutable_file_type)

    if tag == definitions.StructuredCloneTags.DIRECTORY:
      return Directory(path=self._ReadBlobString())

    raise errors.ParserError(
        "Unsupported StructuredCloneTag", definitions.StructuredCloneTags(tag)
    )

  def _StartRead(self) -> Any:
    """Reads the start of a serialized value.

    Raises:
      ParserError: when an unsupported StructuredDataType,
          StructuredCloneTag or unknown tag is read.
    """
    value: Any = None
    tag, data = self._DecodeTagAndData()
    if tag == definitions.StructuredDataType.NULL:
      value = types.Null()
    elif tag == definitions.StructuredDataType.UNDEFINED:
      value = types.Undefined()
    elif tag == definitions.StructuredDataType.INT32:
      value = data
    elif tag == definitions.StructuredDataType.BOOLEAN:
      value = bool(data)
    elif tag == definitions.StructuredDataType.BOOLEAN_OBJECT:
      value = bool(data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.STRING:
      value = self._DecodeString(data)
    elif tag == definitions.StructuredDataType.STRING_OBJECT:
      value = self._DecodeString(data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.NUMBER_OBJECT:
      _, value = self.decoder.DecodeDouble()
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.BIGINT:
      value = self._DecodeBigInt(data)
    elif tag == definitions.StructuredDataType.BIGINT_OBJECT:
      value = self._DecodeBigInt(data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.DATE_OBJECT:
      _, timestamp = self.decoder.DecodeDouble()
      value = datetime.datetime.fromtimestamp(
          timestamp / 1000, tz=datetime.timezone.utc
      )
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.REGEXP_OBJECT:
      value = self._DecodeRegexp(data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.ARRAY_OBJECT:
      value = types.JSArray()
      for _ in range(data):
        value.values.append(None)
      self._object_stack.append(value)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.OBJECT_OBJECT:
      value = {}
      self._object_stack.append(value)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.BACK_REFERENCE_OBJECT:
      value = self.all_objects[data]
    elif tag == definitions.StructuredDataType.ARRAY_BUFFER_OBJECT_V2:
      value = self._DecodeArrayBuffer(tag, data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.ARRAY_BUFFER_OBJECT:
      value = self._DecodeArrayBuffer(tag, data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.RESIZABLE_ARRAY_BUFFER_OBJECT:
      value = self._DecodeArrayBuffer(tag, data)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.TYPED_ARRAY_OBJECT_V2:
      _, array_type = self.decoder.DecodeUint64()
      self._DecodeTypedArray(array_type, data)
    elif tag == definitions.StructuredDataType.TYPED_ARRAY_OBJECT:
      _, number_elements = self.decoder.DecodeUint64()
      value = self._DecodeTypedArray(data, number_elements)
    elif tag == definitions.StructuredDataType.MAP_OBJECT:
      value = {}
      self._object_stack.append(value)
      self.all_objects.append(value)
    elif tag == definitions.StructuredDataType.SET_OBJECT:
      value = types.JSSet()
      self._object_stack.append(value)
      self.all_objects.append(value)
    elif tag <= definitions.StructuredDataType.FLOAT_MAX:
      value = struct.unpack("<d", struct.pack("<II", data, tag))[0]
    elif (
        definitions.StructuredDataType.TYPED_ARRAY_V1_INT8
        <= tag
        <= definitions.StructuredDataType.TYPED_ARRAY_V1_UINT8_CLAMPED
    ):
      value = self._DecodeTypedArray(tag, data)

    elif tag in definitions.StructuredCloneTags.__members__.values():
      value = self._DecodeStructuredCloneTypes(tag, data)

    elif tag in definitions.StructuredDataType.__members__.values():
      raise errors.ParserError(
          "Unsupported StructuredDataType", definitions.StructuredDataType(tag)
      )
    else:
      raise errors.ParserError("Unknown tag", hex(tag))

    # align the stream to an 8 byte boundary
    offset = self.decoder.stream.tell() % 8
    if offset:
      _, slack_bytes = self.decoder.ReadBytes(8 - offset)  # pylint: disable=unused-variable
    return value

  @classmethod
  def FromDecoder(
      cls, decoder: utils.StreamDecoder, base_offset: int = 0
  ) -> Any:
    """Decodes the parsed JavaScript object from the StreamDecoder.

    Args:
      decoder: the StreamDecoder.
      base_offset: the base offset.

    Returns:
      The class instance.
    """
    return cls(decoder).DecodeValue()

  @classmethod
  def FromBytes(cls, raw_data: bytes, base_offset: int = 0) -> Any:
    """Returns the parsed JavaScript object from the raw bytes.

    Args:
      raw_data: the raw data to deserialize/parse.

    Returns:
      A python representation of the parsed JavaScript object.
    """
    if raw_data.startswith(definitions.FRAME_HEADER):
      uncompressed_data = bytearray()
      pos = len(definitions.FRAME_HEADER)
      while pos < len(raw_data):
        is_uncompressed = raw_data[pos]
        block_size = int.from_bytes(
            raw_data[pos + 1 : pos + 4], byteorder="little", signed=False
        )
        masked_checksum = int.from_bytes(  # pylint: disable=unused-variable
            raw_data[pos + 4 : pos + 9], byteorder="little", signed=False
        )
        if is_uncompressed:
          uncompressed_data += raw_data[pos + 8 : pos + 8 + block_size - 4]
        else:
          try:
            uncompressed_data += snappy.decompress(
                raw_data[pos + 8 : pos + 8 + block_size - 4]
            )
          except snappy.UncompressError as err:
            raise errors.ParserError("Failed to decompress", err)
        pos += block_size + 4
    else:
      try:
        uncompressed_data = snappy.decompress(raw_data)
      except snappy.UncompressError as err:
        raise errors.ParserError("Failed to decompress", err)
    stream = io.BytesIO(uncompressed_data)

    return cls.FromStream(stream=stream, base_offset=base_offset)
