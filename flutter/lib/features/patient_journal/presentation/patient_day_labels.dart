import 'package:flutter/widgets.dart';
import 'package:intl/intl.dart';

import '../../../core/l10n/app_localizations.dart';
import '../../reminders/domain/reminder_data.dart';
import '../domain/patient_journal_data.dart';

/// What a journal event was and when, e.g. "A conversation at 9:20 AM" (P4's
/// rows without a sentence, P6's answer source).
String patientDayLabel(BuildContext context, JournalEntry e, String zone) {
  final s = AppLocalizations.of(context),
      time = DateFormat.jm(
        Localizations.localeOf(context).languageCode,
      ).format(PatientTime.local(e.occurredAt, zone));
  return switch (e.type) {
    'encounter' =>
      e.person == null
          ? s.patientDayEncounter(time)
          : s.patientDayMet(e.person!.name, time),
    'conversation_segment' => s.patientDayTalk(time),
    'reminder' => s.patientDayReminder(time),
    'user_requested_recording' => s.patientDayRecording(time),
    'notable_moment_captured' => s.patientDayMoment(time),
    'document_captured' => s.patientDayDocument(time),
    'voice_query' => s.patientDayQuestion(time),
    'mind_game_session' => s.patientDayGame(time),
    'memory_paused' => s.patientDayPaused(time),
    'memory_resumed' => s.patientDayResumed(time),
    _ => s.patientDayEvent(time),
  };
}
