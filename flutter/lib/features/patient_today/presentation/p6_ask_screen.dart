import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';

import '../../../core/l10n/app_localizations.dart';
import '../../../core/router/remori_routes.dart';
import '../../../core/theme/remori_theme.dart';
import '../../patient_journal/domain/patient_journal_data.dart';
import '../../patient_journal/presentation/patient_day_labels.dart';
import '../../patient_journal/presentation/patient_journal_providers.dart';
import '../data/ask_repository.dart';
import 'ask_providers.dart';

/// P6: the patient asks about their day by voice or text; `/assist` answers
/// from their memories (spec D45).
class P6AskScreen extends ConsumerStatefulWidget {
  const P6AskScreen({super.key});

  @override
  ConsumerState<P6AskScreen> createState() => _P6AskScreenState();
}

class _P6AskScreenState extends ConsumerState<P6AskScreen> {
  final _question = TextEditingController();

  @override
  void dispose() {
    _question.dispose();
    super.dispose();
  }

  void _ask(String question) {
    FocusScope.of(context).unfocus();
    ref.read(askControllerProvider.notifier).ask(question);
  }

  /// The first journal event the answer used that the phone has cached.
  JournalEntry? _source(AskAnswer answer, List<JournalEntry> entries) {
    for (final id in answer.sourceEventIds) {
      for (final e in entries) {
        if (e.id == id) return e;
      }
    }
    return null;
  }

  @override
  Widget build(BuildContext context) {
    final s = AppLocalizations.of(context);
    final ask = ref.watch(askControllerProvider);
    final journal = ref.watch(patientJournalKeyProvider);
    final entries =
        ref.watch(patientJournalDataProvider).value?.entries ?? const [];
    final answer = ask.answer;
    final source = answer == null ? null : _source(answer, entries);
    if (answer != null && source == null && answer.sourceEventIds.isNotEmpty) {
      // The answer used events the phone hasn't fetched yet: refresh My Day.
      ref.watch(patientJournalRefreshProvider);
    }
    ref.listen(askControllerProvider, (previous, next) {
      if (next.status == AskStatus.listening) {
        _question.text = next.heard;
      } else if (next.status == AskStatus.thinking) {
        _question.clear();
      }
      final cited = next.answer?.sourceEventIds ?? const [];
      if (previous?.status != AskStatus.answered &&
          next.status == AskStatus.answered &&
          cited.isNotEmpty) {
        ref
            .read(patientJournalRefreshProvider.notifier)
            .refresh(resetFailures: false);
      }
    });
    final listening = ask.status == AskStatus.listening;
    final thinking = ask.status == AskStatus.thinking;
    final language = Localizations.localeOf(context).languageCode;

    return PopScope(
      canPop: context.canPop(),
      onPopInvokedWithResult: (didPop, result) {
        if (!didPop) context.goNamed(RemoriScreen.p1.name);
      },
      child: SafeArea(
        child: ListView(
          padding: const EdgeInsets.all(20),
          children: [
            Row(
              children: [
                Expanded(
                  child: Align(
                    alignment: AlignmentDirectional.centerStart,
                    child: TextButton.icon(
                      onPressed: () {
                        if (context.canPop()) {
                          context.pop();
                        } else {
                          context.goNamed(RemoriScreen.p1.name);
                        }
                      },
                      style: TextButton.styleFrom(
                        minimumSize: const Size(64, 64),
                        textStyle: const TextStyle(fontSize: 22),
                      ),
                      icon: const BackButtonIcon(),
                      label: Text(s.patientMemoryBack),
                    ),
                  ),
                ),
                Flexible(
                  child: Text(
                    s.askPhaseTwo,
                    style: const TextStyle(
                      fontSize: 22,
                      color: RemoriColors.purple,
                    ),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 12),
            Text(
              s.ask,
              style: const TextStyle(fontSize: 32, fontWeight: FontWeight.w600),
            ),
            const SizedBox(height: 24),
            Center(
              child: Semantics(
                button: true,
                enabled: !thinking,
                label: listening ? s.askListening : s.askTapSpeak,
                child: ExcludeSemantics(
                  child: Material(
                    color: thinking
                        ? RemoriColors.purple.withValues(alpha: 0.5)
                        : RemoriColors.purple,
                    shape: const CircleBorder(),
                    child: InkWell(
                      customBorder: const CircleBorder(),
                      onTap: thinking
                          ? null
                          : () => ref
                                .read(askControllerProvider.notifier)
                                .voice(language == 'ar' ? 'ar_EG' : 'en_US'),
                      child: SizedBox(
                        width: 150,
                        height: 150,
                        child: Icon(
                          listening ? Icons.mic : Icons.mic_none,
                          size: 64,
                          color: Colors.white,
                        ),
                      ),
                    ),
                  ),
                ),
              ),
            ),
            const SizedBox(height: 12),
            Text(
              listening ? s.askListening : s.askTapSpeak,
              textAlign: TextAlign.center,
              style: const TextStyle(fontSize: 24, fontWeight: FontWeight.w600),
            ),
            const SizedBox(height: 24),
            TextField(
              controller: _question,
              enabled: !thinking,
              readOnly: listening,
              inputFormatters: [LengthLimitingTextInputFormatter(1000)],
              textInputAction: TextInputAction.send,
              onSubmitted: _ask,
              style: const TextStyle(fontSize: 22),
              decoration: InputDecoration(
                hintText: s.askQuestionHint,
                enabledBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(14),
                  borderSide: const BorderSide(color: RemoriColors.purple),
                ),
                disabledBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(14),
                  borderSide: const BorderSide(color: RemoriColors.purple),
                ),
                focusedBorder: OutlineInputBorder(
                  borderRadius: BorderRadius.circular(14),
                  borderSide: const BorderSide(
                    color: RemoriColors.purple,
                    width: 2,
                  ),
                ),
                contentPadding: const EdgeInsets.all(14),
              ),
            ),
            if (ask.status != AskStatus.idle && !listening) ...[
              const SizedBox(height: 16),
              Container(
                padding: const EdgeInsets.all(16),
                decoration: BoxDecoration(
                  color: const Color(0xfffff4e6),
                  border: Border.all(color: RemoriColors.purple, width: 2),
                  borderRadius: BorderRadius.circular(16),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    if (ask.heard.isNotEmpty) ...[
                      Text(
                        ask.heard,
                        style: const TextStyle(
                          fontSize: 22,
                          color: Color(0xff4d4d4d),
                        ),
                      ),
                      const SizedBox(height: 10),
                    ],
                    Text(
                      switch (ask.status) {
                        AskStatus.answered => answer!.answer,
                        AskStatus.thinking => s.askThinking,
                        AskStatus.noMic => s.askNoMic,
                        _ => s.askFailed,
                      },
                      style: TextStyle(
                        fontSize: ask.status == AskStatus.answered ? 26 : 22,
                        fontWeight: ask.status == AskStatus.answered
                            ? FontWeight.w600
                            : FontWeight.normal,
                        height: 1.4,
                      ),
                    ),
                    if (ask.status == AskStatus.answered &&
                        source != null &&
                        journal != null) ...[
                      const SizedBox(height: 10),
                      Align(
                        alignment: AlignmentDirectional.centerStart,
                        child: Container(
                          padding: const EdgeInsets.symmetric(
                            horizontal: 14,
                            vertical: 6,
                          ),
                          decoration: BoxDecoration(
                            color: RemoriColors.surface,
                            border: Border.all(color: RemoriColors.purple),
                            borderRadius: BorderRadius.circular(999),
                          ),
                          child: Text(
                            patientDayLabel(context, source, journal.$3),
                            style: const TextStyle(
                              fontSize: 22,
                              color: RemoriColors.purple,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ),
                      ),
                    ],
                  ],
                ),
              ),
            ],
          ],
        ),
      ),
    );
  }
}
