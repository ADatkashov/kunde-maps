import 'dart:async';
import 'dart:io';

import 'package:audioplayers/audioplayers.dart';
import 'package:flutter/services.dart' show rootBundle;
import 'package:flutter_tts/flutter_tts.dart';

/// Spoken guidance. Replaceable in tests and in apps with their own TTS.
abstract class VoiceGuide {
  /// Speaks [text]; returns false when the language is not available.
  /// [active] is re-checked right before speaking so a stale prompt is dropped.
  Future<bool> speak(String language, String text, bool Function() active);
  Future<void> stop();
}

/// Text to speech through `flutter_tts`.
class TtsVoiceGuide implements VoiceGuide {
  final _tts = FlutterTts();
  bool _configured = false;

  @override
  Future<bool> speak(
    String language,
    String text,
    bool Function() active,
  ) async {
    final locale = switch (language) {
      'kk' => 'kk-KZ',
      'en' => 'en-US',
      _ => 'ru-RU',
    };
    try {
      if (await _tts.isLanguageAvailable(locale) != true) return false;
      if (!_configured && Platform.isIOS) {
        await _tts.setIosAudioCategory(IosTextToSpeechAudioCategory.playback, [
          IosTextToSpeechAudioCategoryOptions.duckOthers,
        ], IosTextToSpeechAudioMode.voicePrompt);
        _configured = true;
      }
      await _tts.setLanguage(locale);
      if (!active()) return true;
      await _tts.speak(text, focus: true);
      return true;
    } catch (_) {
      return false;
    }
  }

  @override
  Future<void> stop() async {
    await _tts.stop();
  }
}

/// Kazakh guidance clips bundled with the SDK (assets/voice/kk), synthesized with the espeak-ng `kk` voice
/// (see tool/generate_kk_voice.sh). The navigation phrase set is finite — eight actions plus spelled-out
/// distances — so recorded clips cover every prompt the controller composes, with no network and no
/// device voice download. System TTS stays first choice wherever the device actually has a kk voice.
const kkActionClips = <String, String>{
  'Тура жүріңіз': 'straight',
  'Оңға бұрылыңыз': 'right',
  'Солға бұрылыңыз': 'left',
  'Кері бұрылыңыз': 'uturn',
  'Айналмалы қозғалысқа кіріңіз': 'roundabout',
  'Түсіңіз': 'exit',
  'Межелі орын алда': 'destination',
  'Межелі жерге жеттіңіз': 'arrived',
};

final _kkDistance = RegExp(r'^(\d+)\s+метрден кейін,\s*(.+)$');

/// Clip assets (relative to assets/) for a composed kk prompt, or null when the text is not a known
/// navigation phrase (server-supplied maneuver text stays with system TTS). Pure and testable.
List<String>? kkClipsFor(String text) {
  final trimmed = text.trim();
  final action = kkActionClips[trimmed];
  if (action != null) return ['voice/kk/$action.mp3'];
  final match = _kkDistance.firstMatch(trimmed);
  if (match == null) return null;
  final act = kkActionClips[match.group(2)!.trim()];
  if (act == null) return null;
  final meters = int.tryParse(match.group(1)!);
  if (meters == null || meters <= 0) return null;
  return [...kkNumberClips(meters), 'voice/kk/suffix.mp3', 'voice/kk/$act.mp3'];
}

/// Spelled-out Kazakh number clips for a distance in metres: 300 -> [n3, hundred], 120 -> [hundred, t20].
List<String> kkNumberClips(int n) {
  final clips = <String>[];
  void digit(int d, String ten) {
    if (d == 1) {
      clips.add(ten);
    } else if (d > 1) {
      clips.addAll(['voice/kk/n$d.mp3', ten]);
    }
  }

  final thousands = n ~/ 1000;
  if (thousands == 1) {
    clips.add('voice/kk/thousand.mp3');
  } else if (thousands > 1) {
    digit(thousands, 'voice/kk/thousand.mp3');
  }
  digit((n % 1000) ~/ 100, 'voice/kk/hundred.mp3');
  final tens = (n % 100) ~/ 10;
  if (tens > 0) clips.add('voice/kk/t${tens}0.mp3');
  final units = n % 10;
  if (units > 0) clips.add('voice/kk/n$units.mp3');
  return clips;
}

/// Bundled kk clips first for Kazakh, system TTS as the fallback. (The reverse order proved silent in the
/// field: Android can report `kk-KZ` as available while no kk voice data is downloaded, and flutter_tts then
/// completes "successfully" with no audio — so availability alone must never gate the clips.)
class BundledClipVoiceGuide implements VoiceGuide {
  BundledClipVoiceGuide({VoiceGuide? fallback, AudioPlayer? player})
    : _fallback = fallback ?? TtsVoiceGuide(),
      // ignore: prefer_initializing_formals
      _player = player;

  final VoiceGuide _fallback;

  /// Created on first actual clip playback: an AudioPlayer touches platform channels in its constructor,
  /// which must not happen for hosts/tests that only use system TTS.
  AudioPlayer? _player;
  AudioPlayer get _audio => _player ??= AudioPlayer();

  @override
  Future<bool> speak(
    String language,
    String text,
    bool Function() active,
  ) async {
    if (language == 'kk') {
      final clips = kkClipsFor(text);
      if (clips != null && await _playClips(clips, active)) return true;
      // Unknown/server maneuver text, or clip playback failed: system TTS gets its chance below.
    }
    return _fallback.speak(language, text, active);
  }

  Future<bool> _playClips(List<String> clips, bool Function() active) async {
    for (final clip in clips) {
      if (!active()) {
        return true; // stale prompt dropped on purpose, same contract as TtsVoiceGuide
      }
      try {
        final data = await rootBundle.load(
          'packages/kunde_maps_sdk/assets/$clip',
        );
        await _audio.play(BytesSource(data.buffer.asUint8List()));
        await _audio.onPlayerComplete.first.timeout(
          const Duration(seconds: 10),
          onTimeout: () => PlayerState.completed,
        );
      } catch (_) {
        return false;
      }
    }
    return true;
  }

  @override
  Future<void> stop() async {
    await _fallback.stop();
    await _player?.stop();
  }
}
