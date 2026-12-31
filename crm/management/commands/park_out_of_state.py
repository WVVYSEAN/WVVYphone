"""
Move leads whose location isn't California out of the hopper.

The Apify actor can only filter on company state, so a California search still
returns people who list themselves in other states. This parks those leads
rather than deleting them — they keep every field and can be put back with
--restore.
"""
from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from crm.models import Contact, Workspace
from crm.services.locations import is_california


class Command(BaseCommand):
    help = "Park hopper leads that aren't in California (reversible)."

    def add_arguments(self, parser):
        parser.add_argument('--workspace', type=int, required=True,
                            help='Workspace id to sweep.')
        parser.add_argument('--dry-run', action='store_true',
                            help='Report what would move without changing anything.')
        parser.add_argument('--restore', action='store_true',
                            help='Move parked leads back into the hopper.')
        parser.add_argument('--show', type=int, default=15,
                            help='How many example locations to print.')

    def handle(self, *args, **opts):
        try:
            workspace = Workspace.objects.get(pk=opts['workspace'])
        except Workspace.DoesNotExist:
            raise CommandError(f'No workspace with id {opts["workspace"]}.')

        if opts['restore']:
            return self._restore(workspace, opts['dry_run'])

        hopper = Contact.objects.filter(workspace=workspace, stage='hopper')
        leaving, staying = [], 0
        locations = Counter()

        for pk, location in hopper.values_list('pk', 'location'):
            if is_california(location):
                staying += 1
            else:
                leaving.append(pk)
                locations[location or '(no location)'] += 1

        self.stdout.write(f'hopper: {staying + len(leaving)} leads')
        self.stdout.write(f'  staying (California): {staying}')
        self.stdout.write(f'  parking (elsewhere):  {len(leaving)}')
        if locations:
            self.stdout.write('\nmost common parked locations:')
            for loc, n in locations.most_common(opts['show']):
                self.stdout.write(f'  {n:6}  {loc}')

        if opts['dry_run']:
            self.stdout.write(self.style.WARNING('\ndry run — nothing changed'))
            return

        moved = 0
        for chunk in _chunks(leaving, 500):
            moved += Contact.objects.filter(pk__in=chunk).update(stage='parked')
        self.stdout.write(self.style.SUCCESS(f'\nparked {moved} leads'))

    def _restore(self, workspace, dry_run):
        parked = Contact.objects.filter(workspace=workspace, stage='parked')
        count = parked.count()
        if dry_run:
            self.stdout.write(self.style.WARNING(f'dry run — would restore {count} leads'))
            return
        parked.update(stage='hopper')
        self.stdout.write(self.style.SUCCESS(f'restored {count} leads to the hopper'))


def _chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]
