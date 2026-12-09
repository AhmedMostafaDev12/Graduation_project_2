import 'package:speech_to_text/speech_recognition_result.dart';
import 'package:speech_to_text/speech_to_text.dart';

/// The patient's spoken question as text (P6). Behind an interface so tests
/// never touch the microphone.
abstract class SpeechInput {
  /// Starts listening in [localeId] (e.g. `ar_EG`). [onWords] gets the words
  /// heard so far, with `done` on the final result; [onStopped] runs when
  /// listening ends for any reason. False when there is no microphone
  /// permission or no speech recognizer on the phone.
  Future<bool> listen({
    required String localeId,
    required void Function(String words, bool done) onWords,
    required void Function() onStopped,
  });
  Future<void> stop();
  void dispose();
}

/// The phone's own recognizer (Android: Google, iOS: Apple), through
/// `speech_to_text`. The question is never stored on the phone.
class DeviceSpeechInput implements SpeechInput {
  final _speech = SpeechToText();
  bool? _ready;
  void Function()? _stopped;

  @override
  Future<bool> listen({
    required String localeId,
    required void Function(String words, bool done) onWords,
    required void Function() onStopped,
  }) async {
    _stopped = onStopped;
    _ready ??= await _speech.initialize(
      onStatus: (status) {
        if (status == SpeechToText.doneStatus ||
            status == SpeechToText.notListeningStatus) {
          _stopped?.call();
        }
      },
      onError: (_) => _stopped?.call(),
    );
    if (_ready != true) return false;
    await _speech.listen(
      listenOptions: SpeechListenOptions(
        localeId: localeId,
        listenFor: const Duration(seconds: 30),
        pauseFor: const Duration(seconds: 4),
        partialResults: true,
        cancelOnError: true,
        listenMode: ListenMode.dictation,
      ),
      onResult: (SpeechRecognitionResult result) =>
          onWords(result.recognizedWords, result.finalResult),
    );
    return true;
  }

  @override
  Future<void> stop() => _speech.stop();

  @override
  void dispose() {
    _stopped = null;
    _speech.cancel();
  }
}
