import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../../core/api/api_providers.dart';
import '../data/ask_repository.dart';
import '../data/speech_input.dart';
import '../domain/patient_today_data.dart';
import 'patient_today_providers.dart';

final speechInputProvider = Provider.autoDispose<SpeechInput>((ref) {
  final speech = DeviceSpeechInput();
  ref.onDispose(speech.dispose);
  return speech;
});

final askRepositoryProvider = Provider.autoDispose
    .family<AskRepository, PatientTodayKey>((ref, key) {
      final repo = AskRepository(ref.watch(apiClientProvider), key);
      ref.onDispose(repo.dispose);
      return repo;
    });

enum AskStatus { idle, listening, thinking, answered, failed, noMic }

class AskState {
  const AskState({this.status = AskStatus.idle, this.heard = '', this.answer});
  final AskStatus status;

  /// The words heard so far while listening; the question once asked.
  final String heard;
  final AskAnswer? answer;
}

final askControllerProvider =
    NotifierProvider.autoDispose<AskController, AskState>(AskController.new);

/// P6: one question at a time, spoken or typed, answered by `/assist`.
class AskController extends Notifier<AskState> {
  int _generation = 0;
  PatientTodayKey? _key;
  late SpeechInput _speech;

  @override
  AskState build() {
    _key = ref.watch(patientTodayKeyProvider);
    _speech = ref.watch(speechInputProvider);
    if (_key != null) ref.watch(askRepositoryProvider(_key!));
    ++_generation;
    return const AskState();
  }

  /// The mic button: start listening, or stop early (what was heard is asked).
  Future<void> voice(String localeId) async {
    if (state.status == AskStatus.thinking || _key == null) return;
    if (state.status == AskStatus.listening) {
      await _speech.stop();
      return;
    }
    final generation = ++_generation;
    var asked = false;
    void askOnce(String words) {
      if (asked || words.trim().isEmpty) return;
      asked = true;
      ask(words);
    }

    state = const AskState(status: AskStatus.listening);
    final ok = await _speech.listen(
      localeId: localeId,
      onWords: (words, done) {
        if (!ref.mounted || generation != _generation) return;
        if (done) {
          askOnce(words);
        } else {
          state = AskState(status: AskStatus.listening, heard: words);
        }
      },
      onStopped: () {
        if (!ref.mounted || generation != _generation || asked) return;
        if (state.heard.trim().isNotEmpty) {
          askOnce(state.heard);
        } else {
          state = const AskState();
        }
      },
    );
    if (!ok && ref.mounted && generation == _generation) {
      state = const AskState(status: AskStatus.noMic);
    }
  }

  Future<void> ask(String question) async {
    final text = question.trim(), key = _key;
    if (text.isEmpty || key == null || state.status == AskStatus.thinking) {
      return;
    }
    final generation = ++_generation;
    if (state.status == AskStatus.listening) await _speech.stop();
    if (!ref.mounted || generation != _generation) return;
    state = AskState(status: AskStatus.thinking, heard: text);
    try {
      final answer = await ref.read(askRepositoryProvider(key)).ask(text);
      if (ref.mounted && generation == _generation) {
        state = AskState(
          status: AskStatus.answered,
          heard: text,
          answer: answer,
        );
      }
    } catch (_) {
      // Offline, a server problem or an unexpected reply: a soft "try again".
      if (ref.mounted && generation == _generation) {
        state = AskState(status: AskStatus.failed, heard: text);
      }
    }
  }
}
