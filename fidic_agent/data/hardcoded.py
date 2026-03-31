from .source import DataSource

class HardcodedSource(DataSource):
    """Phase 1 fallback — Silver Book standard data."""

    DEADLINES = {
        "20.2.1": {"days": 28, "description": "Notice of Claim to Employer's Representative",
                   "description_bg": "Уведомление за претенция до Представителя на Работодателя"},
        "20.2.4": {"days": 42, "description": "Fully detailed claim submission",
                   "description_bg": "Подробно обосноване на претенция"},
        "8.5":    {"days": 28, "description": "Extension of Time claim",
                   "description_bg": "Претенция за удължаване на срока"},
        "13.3.1": {"days": 28, "description": "Variation detailed particulars",
                   "description_bg": "Подробни данни за вариация"},
        "3.5.3":  {"days": 42, "description": "Agreement or Determination",
                   "description_bg": "Споразумение или Определение"},
        "14.7":   {"days": 56, "description": "Payment certification",
                   "description_bg": "Сертифициране на плащане"},
        "18.2":   {"days": 14, "description": "Exceptional Event notice",
                   "description_bg": "Уведомление за изключително събитие"},
        "11.1":   {"days": None, "description": "Defects — no fixed deadline, prompt action required",
                   "description_bg": "Дефекти — без фиксиран срок, необходимо е незабавно действие"},
        "9.1":    {"days": None, "description": "Tests on Completion — per programme",
                   "description_bg": "Изпитания при завършване — по програма"},
        "10.1":   {"days": None, "description": "Taking Over — per contract programme",
                   "description_bg": "Приемане — по договорна програма"},
        "12.1":   {"days": None, "description": "Tests After Completion — per contract",
                   "description_bg": "Изпитания след завършване — по договор"},
    }

    CHAINS = {
        "exceptional_event": {
            "triggers": ["18.2", "8.5"],
            "order": "parallel",
            "description": "Exceptional Event triggers notice (18.2, 14d) AND EOT claim (8.5, 28d)",
            "description_bg": "Изключително събитие задейства уведомление (18.2, 14 дни) И претенция за удължаване (8.5, 28 дни)"
        },
        "eot_rejected": {
            "triggers": ["3.5.3"],
            "order": "sequential",
            "description": "Rejected EOT triggers Determination challenge (3.5.3, 42d)",
            "description_bg": "Отхвърлена претенция задейства искане за Определение (3.5.3, 42 дни)"
        },
        "variation_order": {
            "triggers": ["13.3.1"],
            "order": "sequential",
            "description": "Variation order triggers detailed particulars (13.3.1, 28d)",
            "description_bg": "Заповед за вариация задейства подробни данни (13.3.1, 28 дни)"
        },
        "defect_notice": {
            "triggers": ["11.1"],
            "order": "sequential",
            "description": "Defect triggers documentation and correction (11.1, no fixed deadline)",
            "description_bg": "Дефект задейства документиране и корекция (11.1, без фиксиран срок)",
            "assess_also": ["20.2.1"],
            "assess_condition": "If defect causes delay, also trigger claim notice (20.2.1, 28d)"
        },
        "payment_overdue": {
            "triggers": ["14.7", "20.2.1"],
            "order": "sequential",
            "description": "Overdue payment triggers certification (14.7, 56d) then claim (20.2.1, 28d)",
            "description_bg": "Просрочено плащане задейства сертифициране (14.7, 56 дни) и претенция (20.2.1, 28 дни)"
        },
        "safety_incident": {
            "triggers": [],
            "order": "immediate",
            "description": "Safety incident — immediate response, no contractual deadline",
            "description_bg": "Инцидент по безопасност — незабавна реакция, без договорен срок",
            "assess_also": ["8.5"],
            "assess_condition": "If incident causes work stoppage, trigger EOT claim (8.5, 28d)"
        },
        "suspension_by_employer": {
            "triggers": ["8.9", "20.2.1"],
            "order": "parallel",
            "description": "Employer suspension triggers resumption rights (8.9) AND claim (20.2.1, 28d)",
            "description_bg": "Спиране от Работодателя задейства права за възобновяване (8.9) И претенция (20.2.1, 28 дни)"
        }
    }

    def search(self, query: str, top_k: int = 5) -> list:
        """No documents to search in hardcoded mode — returns empty."""
        return []

    def get_deadline(self, clause: str) -> dict:
        return self.DEADLINES.get(clause, None)

    def get_chain(self, event_type: str) -> dict:
        return self.CHAINS.get(event_type, None)
