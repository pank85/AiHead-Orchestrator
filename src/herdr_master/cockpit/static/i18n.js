/* Lightweight zero-dependency i18n helper for AiHead Cockpit (EN / EL). */
(function (global) {
  'use strict';

  const STORAGE_KEY = 'cockpit.lang';
  const SUPPORTED = new Set(['en', 'el']);

  const DICT_EL = {
    // Language toggle
    'lang.switch': 'Εναλλαγή γλώσσας (EN / ΕΛ)',

    // Navigation & menu
    'nav.terminals': 'Τερματικά',
    'nav.inbox': 'Εισερχόμενα',
    'nav.agentChat': 'AgentChat',
    'nav.plans': 'Πλάνα',
    'nav.crons': 'Χρονοπρογράμματα',
    'nav.tasks': 'Εργασίες',
    'nav.manageConnections': 'Διαχείριση συνδέσεων',
    'nav.settings': 'Ρυθμίσεις',
    'nav.skills': 'Δεξιότητες',
    'nav.experts': 'Ειδικοί',
    'nav.system': 'Σύστημα / Εργαλεία',
    'nav.persona': 'Περσόνα',
    'nav.vault': 'Θησαυροφυλάκιο',

    // Sidebar / Fleet
    'fleet.eyebrow': 'ΔΙΚΤΥΟ ΕΝΤΟΛΩΝ',
    'fleet.title': 'Στόλος',
    'fleet.local': 'Τοπικό',
    'fleet.connecting': 'ΣΥΝΔΕΣΗ',
    'fleet.connectingEllipsis': 'Σύνδεση…',
    'fleet.filterPlaceholder': 'Φίλτρο… (/)',
    'fleet.filterLabel': 'Φιλτράρισμα τερματικών',
    'fleet.showFinished': 'Εμφάνιση ολοκληρωμένων τερματικών',
    'fleet.fin': 'Ολοκλ.',
    'fleet.eventStream': 'ΡΟΗ ΣΥΜΒΑΝΤΩΝ',
    'fleet.collapse': 'Σύμπτυξη πλαϊνής μπάρας στόλου',
    'fleet.toggle': 'Εναλλαγή πλαϊνής μπάρας στόλου',
    'fleet.help': 'Βοήθεια στόλου',
    'fleet.helpToggle': 'Εναλλαγή βοήθειας στόλου',
    'fleet.runCommand': 'Εκτέλεση εντολής',
    'fleet.newTerminal': 'Νέο τερματικό',
    'fleet.fastLaunch': 'Γρήγορη εκκίνηση: επιλογή φακέλου, εκκίνηση με προεπιλογές',
    'fleet.settingsAndConn': 'Ρυθμίσεις & Συνδέσεις',
    'fleet.noMatching': 'Δεν βρέθηκαν τερματικά.',
    'fleet.finished': 'Ολοκληρωμένα',
    'fleet.standalone': 'Αυτόνομο',
    'fleet.cockpitServer': 'Διακομιστής Cockpit',
    'fleet.selectTerminal': 'Επιλογή τερματικού',
    'fleet.coreOffline': 'Πυρήνας εκτός σύνδεσης',

    // Connection statuses
    'conn.connected': 'Συνδεδεμένο',
    'conn.connecting': 'Σύνδεση',
    'conn.error': 'Σφάλμα σύνδεσης',
    'conn.disconnected': 'Αποσυνδεδεμένο',
    'conn.connection': 'Σύνδεση',
    'conn.activeConnection': 'Ενεργή σύνδεση hc ή κόμβος',

    // Common buttons & actions
    'btn.refresh': 'Ανανέωση',
    'btn.addTask': 'Προσθήκη εργασίας',
    'btn.saveTask': 'Αποθήκευση εργασίας',
    'btn.delete': 'Διαγραφή',
    'btn.save': 'Αποθήκευση',
    'btn.cancel': 'Ακύρωση',
    'btn.close': 'Κλείσιμο',
    'btn.confirm': 'Επιβεβαίωση',
    'btn.reply': 'Απάντηση',
    'btn.send': 'Αποστολή',
    'btn.sendReply': 'Αποστολή απάντησης',
    'btn.openSession': 'Άνοιγμα συνεδρίας',
    'btn.pause': 'Παύση',
    'btn.resume': 'Συνέχεια',
    'btn.clear': 'Καθαρισμός',
    'btn.clearNonPending': 'Καθαρισμός μη εκκρεμών',
    'btn.filter': 'Φίλτρο',
    'btn.edit': 'Επεξεργασία',
    'btn.runNow': 'Εκτέλεση τώρα',
    'btn.launch': 'Εκκίνηση',
    'btn.browse': 'Περιήγηση',
    'btn.dismiss': 'Απόρριψη',
    'btn.retry': 'Επανάληψη',
    'btn.show': 'Εμφάνιση',
    'btn.hide': 'Απόκρυψη',
    'btn.approve': 'Έγκριση',
    'btn.requestChanges': 'Αίτημα αλλαγών',
    'btn.archive': 'Αρχειοθέτηση',
    'btn.ackDismiss': 'Επιβεβαίωση / Απόρριψη',
    'btn.sendFollowUp': 'Αποστολή συνέχειας',
    'btn.import': 'Εισαγωγή',
    'btn.exportAll': 'Εξαγωγή όλων (.json)',
    'btn.newCron': 'Νέο χρονοπρόγραμμα',
    'btn.saveCron': 'Αποθήκευση χρονοπρογράμματος',
    'btn.newExpert': '+ Νέος Ειδικός',
    'btn.saveExpert': 'Αποθήκευση Ειδικού',
    'btn.saveSecret': 'Αποθήκευση μυστικού',
    'btn.addConnection': 'Προσθήκη σύνδεσης',
    'btn.reloadDisk': 'Επαναφόρτωση από δίσκο',
    'btn.discardEdits': 'Απόρριψη αλλαγών',
    'btn.discardUnsaved': 'Απόρριψη μη αποθηκευμένων αλλαγών',
    'btn.saveAllSettings': 'Αποθήκευση όλων των ρυθμίσεων',
    'btn.installHc': 'Εγκατάσταση hc',

    // Terminal workspace
    'terminals.title': 'Χώρος τερματικών',
    'terminals.help': 'Βοήθεια τερματικών',
    'terminals.helpToggle': 'Εναλλαγή βοήθειας τερματικών',
    'terminals.fontDecrease': 'Μείωση μεγέθους γραμματοσειράς τερματικού',
    'terminals.fontIncrease': 'Αύξηση μεγέθους γραμματοσειράς τερματικού',
    'terminals.splitView': 'Διαίρεση προβολής',
    'terminals.focusView': 'Εστίαση προβολής',
    'terminals.closeIdleTabs': 'Κλείσιμο ανενεργών καρτελών',
    'terminals.empty': 'Επιλέξτε ένα τερματικό από τον στόλο για να ξεκινήσετε.',
    'terminals.goToSkills': 'Μετάβαση στην εγκατάσταση δεξιοτήτων',
    'terminals.sendPlaceholder': 'Στείλτε ένα μήνυμα σε αυτό το τερματικό',
    'terminals.force': 'Εξαναγκασμός',
    'terminals.quickKeys': 'ΓΡΗΓΟΡΑ ΠΛΗΚΤΡΑ',
    'terminals.attach': 'Επισύναψη',
    'terminals.interrupt': 'Διακοπή',
    'terminals.keep': 'Διατήρηση',
    'terminals.labels': 'Ετικέτες',
    'terminals.kill': 'Τερματισμός',
    'terminals.remove': 'Αφαίρεση',
    'terminals.voiceInput': 'Φωνητική εισαγωγή (Alt+M)',
    'terminals.cancelVoice': 'Ακύρωση φωνητικής εισαγωγής',

    // Inbox
    'inbox.eyebrow': 'ΚΕΝΤΡΟ ΠΡΟΣΟΧΗΣ',
    'inbox.title': 'Εισερχόμενα',
    'inbox.subtitle': 'Ερωτήσεις, εμπόδια και ενημερώσεις σε ένα μέρος.',
    'inbox.helpSummary': '? Βοήθεια εισερχομένων',
    'inbox.filterPending': 'Εκκρεμή',
    'inbox.filterQuestions': 'Ερωτήσεις',
    'inbox.filterUpdates': 'Ενημερώσεις',
    'inbox.filterAll': 'Όλα',
    'inbox.reminders': 'Υπενθυμίσεις κύκλου ζωής',
    'inbox.empty': 'Δεν υπάρχουν στοιχεία σε αυτή την προβολή.',
    'inbox.untitled': 'Χωρίς τίτλο',
    'inbox.choicesAvailable': 'Διαθέσιμες επιλογές',
    'inbox.recommended': 'Προτεινόμενο',
    'inbox.replyPrefix': 'Απάντηση',
    'inbox.deliveryFailed': 'Αποτυχία παράδοσης',
    'inbox.replyPlaceholder': 'Γράψτε μια απάντηση... (Enter ή Ctrl+Enter για αποστολή)',
    'inbox.followUpPlaceholder': 'Γράψτε μια απάντηση συνέχειας... (Enter ή Ctrl+Enter για αποστολή)',

    // AgentChat
    'agentChat.title': 'AgentChat',
    'agentChat.subtitle': 'Ολοκληρωμένες απαντήσεις από τις συνεδρίες σας.',
    'agentChat.all': 'Όλα',
    'agentChat.you': 'Εσείς',
    'agentChat.replyTo': 'Απάντηση σε',
    'agentChat.chooseSession': 'επιλέξτε ενεργή συνεδρία',
    'agentChat.replyTargetDefault': 'Απάντηση σε: επιλέξτε ενεργή συνεδρία',
    'agentChat.placeholder': 'Γράψτε μια απάντηση…',
    'agentChat.empty': 'Δεν υπάρχουν ολοκληρωμένες απαντήσεις ακόμη.',
    'agentChat.waitingTranscript': 'Αναμονή για αντίστοιχη τοπική καταγραφή.',

    // Plans
    'plans.eyebrow': 'ΚΕΝΤΡΟ ΑΠΟΦΑΣΕΩΝ',
    'plans.title': 'Πλάνα',
    'plans.subtitle': 'Εξετάστε την εργασία και λάβετε την επόμενη απόφαση.',
    'plans.helpSummary': '? Βοήθεια πλάνων',
    'plans.filterAll': 'Όλα',
    'plans.filterPending': 'Εκκρεμή',
    'plans.filterApprovedAi': 'Εγκρίθηκε από AI',
    'plans.filterApproved': 'Εγκρίθηκε',
    'plans.listTitle': 'Λίστα πλάνων',
    'plans.selectPrompt': 'Επιλέξτε ένα πλάνο για επισκόπηση.',
    'plans.empty': 'Δεν βρέθηκαν πλάνα σε αυτή την προβολή.',
    'plans.untitled': 'Πλάνο χωρίς τίτλο',
    'plans.notePlaceholder': 'Γράψτε απάντηση, σχόλιο ή σημειώσεις αναθεώρησης...',
    'plans.decisionNote': 'Σημείωση απόφασης',
    'plans.noSourceTerminal': 'Δεν υπάρχει συνδεδεμένο τερματικό προέλευσης για αυτό το πλάνο',
    'plans.sectionMissing': 'Αυτή η ενότητα δεν παρασχέθηκε για αυτή την εκτέλεση.',
    'plans.runArtifacts': 'Αρχεία εκτέλεσης',
    'plans.tab.plan': '1. Πλάνο',
    'plans.tab.summary': '2. Σύνοψη & Αποφάσεις Persona / AiHead',
    'plans.tab.spec': '3. Προδιαγραφή',
    'plans.tab.prompt': '4. Αρχική Απαίτηση',

    // Crons
    'crons.eyebrow': 'ΠΡΟΓΡΑΜΜΑΤΙΣΜΕΝΕΣ ΕΡΓΑΣΙΕΣ',
    'crons.title': 'Χρονοπρογράμματα',
    'crons.subtitle': 'Προγραμματισμένες προτροπές και εντολές που εκτελούνται ως τερματικά σε έναν κεντρικό υπολογιστή.',
    'crons.helpSummary': '? Βοήθεια χρονοπρογραμμάτων',
    'crons.volatile': 'Μη μόνιμο (εφαρμογή Windows)',
    'crons.empty': 'Δεν υπάρχουν χρονοπρογράμματα ακόμη. Δημιουργήστε ένα με «Νέο χρονοπρόγραμμα» ή ζητήστε από μια συνεδρία AiHead να προγραμματίσει ένα.',
    'crons.emptyVolatile': 'Δεν υπάρχουν χρονοπρογράμματα. Το Cockpit εκτελείται σε μη μόνιμη λειτουργία: τα χρονοπρογράμματα διαγράφονται όταν κλείσει η εφαρμογή.',
    'crons.editTitle': 'Επεξεργασία χρονοπρογράμματος',
    'crons.col.enabled': 'Ενεργό',
    'crons.col.name': 'Όνομα',
    'crons.col.schedule': 'Πρόγραμμα',
    'crons.col.kind': 'Είδος',
    'crons.col.host': 'Κόμβος',
    'crons.col.source': 'Πηγή',
    'crons.col.lastRun': 'Τελευταία εκτέλεση',
    'crons.col.actions': 'Ενέργειες',
    'crons.kind.prompt': 'Προτροπή',
    'crons.kind.command': 'Εντολή',
    'crons.source.ai': 'AI',
    'crons.source.user': 'Χρήστης',
    'crons.notRun': 'δεν εκτελέστηκε',
    'crons.createdByAi': 'Δημιουργήθηκε από συνεδρία AiHead',
    'crons.field.name': 'Όνομα',
    'crons.field.namePlaceholder': 'π.χ. Νυχτερινή αναφορά κατάστασης',
    'crons.field.schedule': 'Πρόγραμμα (5 πεδία cron)',
    'crons.field.kind': 'Είδος',
    'crons.field.host': 'Κόμβος',
    'crons.field.hostPlaceholder': 'Τοπικός κόμβος',
    'crons.field.cwd': 'Φάκελος εργασίας',
    'crons.field.cwdPlaceholder': 'Αφήστε κενό για την προεπιλογή του κόμβου',
    'crons.field.harness': 'Πλαίσιο (Harness)',
    'crons.field.model': 'Μοντέλο',
    'crons.field.modelPlaceholder': 'Προεπιλογή πλαισίου',
    'crons.field.effort': 'Προσπάθεια',
    'crons.field.timeout': 'Χρονικό όριο (δευτερόλεπτα)',
    'crons.field.timeoutPlaceholder': 'Κανένα',
    'crons.field.prompt': 'Προτροπή',
    'crons.field.commandLine': 'Γραμμή εντολής',
    'crons.field.promptPlaceholder': 'Περιγράψτε την εργασία για τον worker του AiHead',
    'crons.field.commandPlaceholder': 'Εντολή κελύφους προς εκτέλεση στον κόμβο',
    'crons.field.enabled': 'Ενεργό',

    // Tasks
    'tasks.eyebrow': 'ΠΑΡΑΚΟΛΟΥΘΗΣΗ ΕΡΓΑΣΙΩΝ',
    'tasks.title': 'Εργασίες',
    'tasks.subtitle': 'Εργασίες που ξεκίνησε το AiHead, με την τρέχουσα κατάστασή τους.',
    'tasks.helpSummary': '? Βοήθεια εργασιών',
    'tasks.empty': 'Δεν έχουν καταγραφεί εργασίες ακόμη.',
    'tasks.col.status': 'Κατάσταση',
    'tasks.col.objective': 'Στόχος',
    'tasks.col.origin': 'Προέλευση',
    'tasks.col.host': 'Κόμβος',
    'tasks.col.created': 'Δημιουργήθηκε',
    'tasks.col.updated': 'Ενημερώθηκε',
    'tasks.col.session': 'Συνεδρία',
    'tasks.col.actions': 'Ενέργειες',
    'tasks.field.objective': 'Στόχος',
    'tasks.field.objectivePlaceholder': 'Περιγράψτε την εργασία',
    'tasks.field.info': 'Πληροφορίες / λεπτομέρειες',
    'tasks.field.infoPlaceholder': 'Προαιρετικές λεπτομέρειες για την εργασία',
    'tasks.field.origin': 'Προέλευση',
    'tasks.field.status': 'Κατάσταση',
    'tasks.origin.manual': 'Χειροκίνητο',
    'tasks.origin.user': 'Εσείς',
    'tasks.origin.ai': 'AiHead',
    'tasks.origin.cron': 'Χρονοπρόγραμμα',
    'tasks.origin.expert': 'Ειδικός',
    'tasks.sessionClosed': 'κλειστή',
    'tasks.verdict': 'Ετυμηγορία',
    'tasks.objectiveRequired': 'Ο στόχος είναι υποχρεωτικός.',
    'tasks.deleteConfirm': 'Διαγραφή εργασίας',

    // Statuses
    'status.running': 'Εκτελείται',
    'status.pending': 'Εκκρεμεί',
    'status.done': 'Ολοκληρώθηκε',
    'status.completed': 'Ολοκληρώθηκε',
    'status.failed': 'Απέτυχε',
    'status.cancelled': 'Ακυρώθηκε',
    'status.canceled': 'Ακυρώθηκε',
    'status.healthy': 'Υγιές',
    'status.idle': 'Ανενεργό',
    'status.active': 'Ενεργό',
    'status.blocked': 'Μπλοκαρισμένο',
    'status.error': 'Σφάλμα',
    'status.unknown': 'Άγνωστο',
    'status.finished': 'Ολοκληρώθηκε',
    'status.waiting': 'Αναμονή',
    'status.queued': 'Σε ουρά',
    'status.scheduled': 'Προγραμματισμένο',
    'status.approved': 'Εγκρίθηκε',
    'status.approved_by_ai': 'Εγκρίθηκε από AI',
    'status.changes_requested': 'Αιτήθηκαν αλλαγές',
    'status.archived': 'Αρχειοθετημένο',
    'status.question': 'Ερώτηση',
    'status.blocker': 'Εμπόδιο',
    'status.update': 'Ενημέρωση',
    'status.answered': 'Απαντήθηκε',
    'status.dismissed': 'Απορρίφθηκε',
    'status.saved': 'Αποθηκευμένο',

    // Skills, Settings, System, Persona, Vault, Experts
    'skills.eyebrow': 'ΓΝΩΣΗ & ΑΝΑΘΕΣΗ',
    'skills.title': 'Κέντρο Δεξιοτήτων',
    'skills.subtitle': 'Εξετάστε το εγχειρίδιο. Εκκινήστε με πρόθεση.',
    'settings.eyebrow': 'ΔΙΑΜΟΡΦΩΣΗ',
    'settings.title': 'Ρυθμίσεις',
    'settings.loading': 'Φόρτωση ρυθμίσεων...',
    'settings.uninstallLocalSkills': 'Απεγκατάσταση τοπικών δεξιοτήτων',
    'system.eyebrow': 'ΕΡΓΑΛΕΙΑ & ΣΥΝΤΗΡΗΣΗ',
    'system.title': 'Σύστημα / Εργαλεία',
    'system.tab.harnesses': 'Συντήρηση κόμβου',
    'system.tab.catalog': 'Κατάλογος & Αξιολογήσεις',
    'system.tab.voice': 'Κλειδιά φωνής & δοκιμή',
    'system.tab.devices': 'Συσκευές & ταυτοποίηση',
    'system.tab.diagnostics': 'Διαγνωστικά',
    'persona.eyebrow': 'ΠΕΡΣΟΝΑ ΑΝΘΡΩΠΙΝΟΥ ΑΡΧΙΤΕΚΤΟΝΑ',
    'persona.reload': 'Επαναφόρτωση όλων από δίσκο',
    'vault.eyebrow': 'ΜΥΣΤΙΚΑ & ΔΙΑΠΙΣΤΕΥΤΗΡΙΑ',
    'vault.title': 'Θησαυροφυλάκιο',
    'vault.subtitle': 'Αποθηκεύστε κρυπτογραφημένα μυστικά με ασφάλεια. Οι τιμές είναι μόνο εγγραφής και δεν επιστρέφονται ποτέ από το API.',
    'vault.stored': 'Αποθηκευμένα μυστικά',
    'vault.filterPlaceholder': 'Φιλτράρισμα κατά εμβέλεια...',
    'vault.empty': 'Δεν υπάρχουν ακόμη αποθηκευμένα μυστικά στο Θησαυροφυλάκιο.',
    'vault.addFirst': 'Προσθήκη πρώτου μυστικού',
    'vault.formTitle': 'Προσθήκη / Ενημέρωση μυστικού',
    'vault.col.key': 'Κλειδί',
    'vault.col.label': 'Ετικέτα',
    'vault.col.scope': 'Εμβέλεια',
    'vault.col.description': 'Περιγραφή',
    'vault.col.updated': 'Ενημερώθηκε',
    'vault.col.actions': 'Ενέργειες',
    'experts.eyebrow': 'ΕΠΑΝΑΧΡΗΣΙΜΟΠΟΙΗΣΙΜΟΙ ΕΙΔΙΚΟΙ',
    'experts.title': 'Ειδικοί',
    'experts.searchPlaceholder': 'Αναζήτηση ειδικών με όνομα, slug, περιγραφή, ετικέτα ή πλαίσιο...',

    // Dialogs
    'dialog.confirmDeleteTitle': 'Επιβεβαίωση διαγραφής',
    'dialog.killTitle': 'Τερματισμός τερματικού;',
    'dialog.killBody': 'Αυτό διακόπτει τη διεργασία. Η ενέργεια δεν μπορεί να αναιρεθεί.',
    'dialog.killConfirm': 'Τερματισμός τερματικού',
    'dialog.labelsTitle': 'Επεξεργασία ετικετών',
    'dialog.labelsAdd': '+ Προσθήκη γραμμής',
    'dialog.labelsSave': 'Αποθήκευση ετικετών',
    'dialog.browseFolders': 'Περιήγηση φακέλων',
    'dialog.useFolder': 'Χρήση αυτού του φακέλου',
    'dialog.connectionsTitle': 'Διαχείριση συνδέσεων',
    'dialog.savedConnections': 'Αποθηκευμένες συνδέσεις',
    'dialog.addConnection': 'Προσθήκη σύνδεσης',
    'dialog.importExperts': 'Εισαγωγή Ειδικών',
    'dialog.uninstallLocalSkillsTitle': 'Απεγκατάσταση τοπικών δεξιοτήτων',
    'dialog.uninstallLocalSkillsNote': 'Αφαιρεί μόνο δεξιότητες χρήστη από τους τοπικούς φακέλους (~/.pi/agent/skills, ~/.agents/skills, ~/.hermes/skills, ~/.gemini/config/skills). Οι ενσωματωμένες δεξιότητες συστήματος δεν αγγίζονται. Οι συμβολικοί σύνδεσμοι (symlinks) απλώς αποσυνδέονται — τα αποθετήρια προορισμού παραμένουν ανέπαφα.',
    'dialog.uninstallLocalSkillsConfirm': 'Απεγκατάσταση',
    'dialog.uninstallLocalSkillsLoading': 'Σάρωση τοπικών φακέλων δεξιοτήτων…',
    'dialog.uninstallLocalSkillsEmpty': 'Δεν βρέθηκαν τοπικές δεξιότητες στους επιτρεπόμενους φακέλους χρήστη.',
    'dialog.uninstallLocalSkillsSymlinkBadge': 'Symlink (στόχος ανέπαφος)',
    'dialog.uninstallLocalSkillsDirBadge': 'Φάκελος',
    'dialog.uninstallLocalSkillsRemoving': 'Απεγκατάσταση…',

    // Quick launch
    'quick.harness': 'Πλαίσιο (Harness)',
    'quick.harnessDefault': 'Προεπιλογή (Αυτόματο)',
    'quick.launchHarness': 'Εκκίνηση πλαισίου',
    'quick.recentFolders': 'Πρόσφατοι φάκελοι',
    'quick.skills': 'Δεξιότητες',
    'quick.experts': 'Ειδικοί',
  };

  function readSavedLang() {
    try {
      const saved = global.localStorage && global.localStorage.getItem(STORAGE_KEY);
      if (saved && SUPPORTED.has(saved)) return saved;
    } catch (_) {
      /* Storage may be unavailable. */
    }
    return 'en';
  }

  let currentLang = readSavedLang();

  function getLang() {
    return currentLang;
  }

  function t(key, fallback) {
    if (currentLang === 'el' && Object.prototype.hasOwnProperty.call(DICT_EL, key)) {
      return DICT_EL[key];
    }
    return fallback !== undefined ? fallback : key;
  }

  function tStatus(raw, fallback) {
    const norm = String(raw || 'unknown').trim().toLowerCase();
    const key = 'status.' + norm;
    if (currentLang === 'el' && Object.prototype.hasOwnProperty.call(DICT_EL, key)) {
      return DICT_EL[key];
    }
    if (fallback !== undefined) return fallback;
    return norm.split('_').map(function (w) {
      return w ? w.charAt(0).toUpperCase() + w.slice(1) : '';
    }).join(' ');
  }

  function applyAttr(el, attr, dataKey, defaultKey) {
    const key = el.getAttribute(dataKey);
    if (!key) return;
    if (el.dataset[defaultKey] === undefined) {
      el.dataset[defaultKey] = attr === 'text' ? el.textContent : (el.getAttribute(attr) || '');
    }
    const val = currentLang === 'el' && Object.prototype.hasOwnProperty.call(DICT_EL, key)
      ? DICT_EL[key]
      : el.dataset[defaultKey];
    if (attr === 'text') {
      el.textContent = val;
    } else {
      el.setAttribute(attr, val);
    }
  }

  function applyTranslations(root) {
    const scope = root || global.document;
    if (!scope || typeof scope.querySelectorAll !== 'function') return;
    scope.querySelectorAll('[data-i18n]').forEach(function (el) {
      applyAttr(el, 'text', 'data-i18n', 'i18nDefault');
    });
    scope.querySelectorAll('[data-i18n-placeholder]').forEach(function (el) {
      applyAttr(el, 'placeholder', 'data-i18n-placeholder', 'i18nDefaultPlaceholder');
    });
    scope.querySelectorAll('[data-i18n-title]').forEach(function (el) {
      applyAttr(el, 'title', 'data-i18n-title', 'i18nDefaultTitle');
    });
    scope.querySelectorAll('[data-i18n-aria-label]').forEach(function (el) {
      applyAttr(el, 'aria-label', 'data-i18n-aria-label', 'i18nDefaultAriaLabel');
    });
  }

  function updateToggleButton() {
    const doc = global.document;
    if (!doc) return;
    const btn = doc.getElementById('lang-toggle');
    if (!btn) return;
    btn.dataset.lang = currentLang;
    btn.setAttribute('aria-pressed', String(currentLang === 'el'));
    const label = t('lang.switch', 'Switch language (EN / ΕΛ)');
    btn.title = label;
    btn.setAttribute('aria-label', label);
    btn.querySelectorAll('[data-lang-opt]').forEach(function (span) {
      span.classList.toggle('is-active', span.dataset.langOpt === currentLang);
    });
  }

  function setLang(nextLang) {
    const normalized = SUPPORTED.has(nextLang) ? nextLang : 'en';
    currentLang = normalized;
    try {
      if (global.localStorage) global.localStorage.setItem(STORAGE_KEY, normalized);
    } catch (_) {
      /* Storage may be unavailable. */
    }
    if (global.document && global.document.documentElement) {
      global.document.documentElement.lang = normalized;
    }
    applyTranslations();
    updateToggleButton();
    if (typeof global.dispatchEvent === 'function' && typeof global.CustomEvent === 'function') {
      global.dispatchEvent(new global.CustomEvent('cockpit:langchange', {detail: {lang: normalized}}));
    }
    return normalized;
  }

  function toggleLang() {
    return setLang(currentLang === 'el' ? 'en' : 'el');
  }

  function init() {
    const doc = global.document;
    if (!doc) return;
    doc.documentElement.lang = currentLang;
    const btn = doc.getElementById('lang-toggle');
    if (btn && !btn.dataset.i18nBound) {
      btn.dataset.i18nBound = '1';
      btn.addEventListener('click', toggleLang);
    }
    applyTranslations(doc);
    updateToggleButton();
  }

  global.CockpitI18n = {
    STORAGE_KEY: STORAGE_KEY,
    DICT_EL: DICT_EL,
    getLang: getLang,
    setLang: setLang,
    toggleLang: toggleLang,
    t: t,
    tStatus: tStatus,
    applyTranslations: applyTranslations,
    init: init,
  };
  global.t = t;

  if (global.document) {
    if (global.document.readyState === 'loading') {
      global.document.addEventListener('DOMContentLoaded', init);
    } else {
      init();
    }
  }
})(typeof window !== 'undefined' ? window : globalThis);
