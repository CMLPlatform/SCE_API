from django.apps import AppConfig


class DssConfig(AppConfig):
    name = 'dss'

    def ready(self):
        from django.db.models.signals import pre_delete
        from .models import McdaSession

        def remove_supply_chains(sender, instance, **kwargs):
            from .tasks import delete_session_supply_chains
            delete_session_supply_chains(instance)

        pre_delete.connect(remove_supply_chains, sender=McdaSession,
                           dispatch_uid="dss_remove_supply_chains", weak=False)
