import 'dart:io';

import 'package:http/http.dart' as http;

import 'config.dart';
import 'errors.dart';

/// Downloads the hosted PMTiles archive to the device so the map tiles work
/// offline (search, routing and glyphs still need the network — the archive
/// is tiles only). Writes are atomic: bytes land in `<name>.part` and are
/// renamed on success, so an interrupted download never leaves a torn file
/// that looks complete. The returned `file://` URL feeds
/// `MapsConfig.copyWith(tileUrl: ...)` directly.
class OfflineTileStore {
  OfflineTileStore({required this.directory, http.Client? client})
    : _client = client ?? http.Client();

  /// Directory owned by the store (typically the app documents directory).
  final Directory directory;
  final http.Client _client;

  static final _namePattern = RegExp(r'^[A-Za-z0-9._-]+$');

  String _safeName(String fileName) {
    if (!_namePattern.hasMatch(fileName) || fileName.contains('..')) {
      throw ArgumentError.value(
        fileName,
        'fileName',
        'plain file name required',
      );
    }
    return fileName;
  }

  File tileFile(String fileName) =>
      File('${directory.path}/${_safeName(fileName)}');

  /// The `file://` URL for a downloaded archive, for `MapsConfig.tileUrl`.
  String tileUrlFor(String fileName) => tileFile(fileName).uri.toString();

  Future<bool> isDownloaded(String fileName) async =>
      tileFile(fileName).exists();

  Future<int> delete(String fileName) async {
    final file = tileFile(fileName);
    if (!await file.exists()) return 0;
    final size = await file.length();
    await file.delete();
    return size;
  }

  /// Downloads [url] (must be HTTPS, no credentials) to [fileName] inside
  /// [directory], reporting 0..1 progress when the server sends a length.
  /// Returns the finished file. Any failure deletes the partial file and
  /// throws a [MapsException] (`network`/`unavailable`) — never a torn tile.
  Future<File> download(
    String url,
    String fileName, {
    void Function(double fraction)? onProgress,
  }) async {
    final uri = secureUrl(url);
    final target = tileFile(fileName);
    final part = File('${target.path}.part');
    if (!await directory.exists()) await directory.create(recursive: true);
    http.StreamedResponse response;
    try {
      response = await _client.send(http.Request('GET', uri));
    } catch (_) {
      throw const MapsException('network');
    }
    if (response.statusCode != 200) {
      if (response.statusCode == 429) {
        throw MapsException('rate', null, response.statusCode);
      }
      throw MapsException('unavailable', null, response.statusCode);
    }
    final total = response.contentLength ?? 0;
    var received = 0;
    try {
      await for (final chunk in response.stream) {
        await part.writeAsBytes(chunk, mode: FileMode.append, flush: false);
        received += chunk.length;
        if (total > 0) onProgress?.call(received / total);
      }
      await part.rename(target.path);
    } catch (_) {
      if (await part.exists()) await part.delete();
      throw const MapsException('network');
    }
    onProgress?.call(1);
    return target;
  }
}
